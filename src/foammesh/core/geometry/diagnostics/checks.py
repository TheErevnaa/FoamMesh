#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""Deterministic VTK surface-readiness checks.

Checks deliberately return bounded highlight samples and never hide an
unavailable/expensive evaluation: ``evaluated=False`` is part of the report.
"""
from __future__ import annotations

import math
from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from enum import Enum

from vtkmodules.vtkCommonDataModel import vtkPolyData
from vtkmodules.vtkFiltersCore import (
    vtkCleanPolyData, vtkFeatureEdges, vtkPolyDataConnectivityFilter, vtkStripper)
from vtkmodules.vtkFiltersModeling import vtkSelectEnclosedPoints

from foammesh.core.quantities import agreeing, count_text


class Severity(str, Enum):
    OK = 'ok'
    INFO = 'info'
    WARNING = 'warning'
    ERROR = 'error'


@dataclass
class Finding:
    kind: str
    count: int
    severity: Severity
    message: str
    locations: tuple[tuple[float, float, float], ...] = ()
    characteristic_size: float | None = None
    #: DP-223. What that size measures. Four checks publish a length,
    #: the small-fragment check publishes a count of cells, and one
    #: column heading cannot speak for both, so the unit travels with
    #: the number instead of standing over the column.
    characteristic_unit: str | None = None
    repairable_by: tuple[str, ...] = ()
    engine_impact: dict[str, str] | None = None
    evaluated: bool = True
    details: dict | None = None


def _diag(polydata) -> float:
    bounds = polydata.GetBounds()
    return math.sqrt(sum((bounds[i * 2 + 1] - bounds[i * 2]) ** 2 for i in range(3))) \
        if polydata.GetNumberOfPoints() else 0.0


def _feature_output(polydata, *, boundary=False, non_manifold=False):
    feature = vtkFeatureEdges()
    feature.SetInputData(polydata)
    feature.BoundaryEdgesOn() if boundary else feature.BoundaryEdgesOff()
    feature.NonManifoldEdgesOn() if non_manifold else feature.NonManifoldEdgesOff()
    feature.FeatureEdgesOff()
    feature.ManifoldEdgesOff()
    feature.Update()
    return feature.GetOutput()


def _samples(polydata, limit: int = 50) -> tuple[tuple[float, float, float], ...]:
    return tuple(tuple(float(value) for value in polydata.GetPoint(i))
                 for i in range(min(limit, polydata.GetNumberOfPoints())))


def open_edges(polydata) -> Finding:
    output = _feature_output(polydata, boundary=True)
    count = int(output.GetNumberOfCells())
    stripper = vtkStripper()
    stripper.SetInputData(output)
    stripper.JoinContiguousSegmentsOn()
    stripper.Update()
    loops = stripper.GetOutput()
    loop_metrics = [{'loop_id': i, 'bbox_diagonal': _cell_bbox_diag(loops, i),
                     'perimeter': _cell_perimeter(loops, i)}
                    for i in range(loops.GetNumberOfCells())]
    size = max((item['bbox_diagonal'] for item in loop_metrics), default=None)
    return Finding(
        'open_edges', count, Severity.OK if count == 0 else Severity.ERROR,
        # DP-366. It used to add "(surface boundary closed)" here, which this
        # check has no way of knowing: it counts edges used by exactly one
        # triangle, and an edge used by three is just as open and is counted
        # somewhere else. `surface_not_closed` answers the closure question.
        'No open boundary edges.' if count == 0 else
        f'{count_text(count, "open boundary edge")} in '
        f'{count_text(loops.GetNumberOfCells(), "loop")}.',
        _samples(output), size, 'm', ('tess.fill_holes',),
        # DP-114. Two engines, two consequences, and only one of them was ever
        # written down. snappy carves a background grid and asks the surface
        # which side of it a point is on, so it tolerates free edges and merely
        # risks a leak; Gmsh's OCC route has to fill a volume the surface
        # bounds, and a surface with a hole in it bounds nothing.
        {'snappy': 'Open surfaces can leak during castellation.',
         'gmsh': 'An open surface cannot bound a volume, so Gmsh refuses it.'},
        details={'loops': loop_metrics})


def _cell_bbox_diag(polydata, cell_id: int) -> float:
    cell = polydata.GetCell(cell_id)
    points = [polydata.GetPoint(cell.GetPointId(i)) for i in range(cell.GetNumberOfPoints())]
    if not points:
        return 0.0
    return math.sqrt(sum((max(p[a] for p in points) - min(p[a] for p in points)) ** 2
                         for a in range(3)))


def _cell_perimeter(polydata, cell_id: int) -> float:
    cell = polydata.GetCell(cell_id)
    points = [polydata.GetPoint(cell.GetPointId(i)) for i in range(cell.GetNumberOfPoints())]
    return sum(_distance(points[i], points[i + 1]) for i in range(len(points) - 1))


def _edge_use_census(polydata, cell_ids=None) -> Counter:
    """How many triangle corners use each undirected edge.

    ``cell_ids`` restricts the census to those triangles while keeping the
    parent surface's point numbering, which is the only way to ask the
    question of one region of a merged surface: splitting the region out
    first and appending its faces back together re-numbers the points along
    every seam between two faces, and every one of those shared edges then
    counts as two boundary edges, so a closed region reports as open.
    """
    uses: Counter = Counter()
    ids_to_walk = (range(polydata.GetNumberOfCells()) if cell_ids is None
                   else cell_ids)
    for face_id in ids_to_walk:
        cell = polydata.GetCell(int(face_id))
        ids = [cell.GetPointId(i) for i in range(cell.GetNumberOfPoints())]
        for start, end in zip(ids, ids[1:] + ids[:1]):
            uses[tuple(sorted((start, end)))] += 1
    return uses


def _shared_edge_repairs(polydata, shared) -> tuple:
    """DP-8887. What mends edges *shared* by more than two triangles: a
    triangle drawn twice goes, and a loose fin. Where walls only meet (a
    baffle, one wall between two regions) there is no fault to mend."""
    if not shared:
        return ()
    from .repair import loose_fins
    drawn = Counter(
        tuple(sorted(cell.GetPointId(i) for i in range(3)))
        for cell in map(polydata.GetCell, range(polydata.GetNumberOfCells()))
        if cell.GetNumberOfPoints() == 3)
    return ((('tess.dedupe',) if any(n > 1 for n in drawn.values()) else ())
            + (('tess.fix_nonmanifold',) if loose_fins(polydata) else ()))


def surface_not_closed(polydata) -> Finding:
    """Edges that are not shared by exactly two triangles.

    DP-366. A surface bounds a volume when every edge has a triangle on each
    side of it, and there are two ways to fail that: an edge with one triangle
    (a hole) and an edge with three or more (a fin, a doubled sheet). Only the
    first was graded. `open_edges` asks vtkFeatureEdges for boundary edges,
    which is the one-triangle category alone, so `annulus_shell` -- 512
    triangles, 168 edges used four times, not one used once -- reported zero
    open edges and the sentence "surface boundary closed" while VTK's own
    `IsSurfaceClosed`, called two findings later in the same report, said the
    surface was open, and while Gmsh refused it outright.

    The count is the plain census rather than a filter's category, so both
    failures land in one number and the repairs it names follow from which
    kind of edge is actually there.
    """
    uses = _edge_use_census(polydata)
    unclosed = {edge: count for edge, count in uses.items() if count != 2}
    boundary = sum(1 for count in unclosed.values() if count < 2)
    shared = len(unclosed) - boundary
    repairs = ((('tess.fill_holes',) if boundary else ())
               + _shared_edge_repairs(polydata, shared))
    parts = []
    if boundary:
        parts.append(f'{count_text(boundary, "edge")} with one triangle')
    if shared:
        parts.append(f'{count_text(shared, "edge")} with more than two')
    return Finding(
        'surface_not_closed', len(unclosed),
        Severity.OK if not unclosed else
        Severity.ERROR if repairs else Severity.WARNING,
        'Every edge is shared by exactly two triangles, so the surface '
        'bounds a volume.' if not unclosed else
        f'The surface does not bound a volume: {", ".join(parts)}.',
        tuple(polydata.GetPoint(edge[0]) for edge in list(unclosed)[:50]),
        repairable_by=repairs,
        engine_impact={
            'snappy': 'Castellation can leak through a surface that does '
                      'not close.',
            'gmsh': 'Gmsh fills a volume the surface bounds, so a surface '
                    'that bounds none is refused.'},
        details={'edges_with_one_triangle': boundary,
                 'edges_with_more_than_two': shared})


def region_shells(polydata, region_cells: dict) -> Finding:
    """Whether each named region's own triangles bound a volume.

    DP-396. A conjugate assembly is several closed bodies that touch, and its
    tessellation read as one surface is *necessarily* not closed: the face the
    bodies share is tessellated once per body, so every edge of it is used
    four times and each of its triangles appears twice. MEASURED on
    ``multiregion/jacketed_pipe.step`` -- 2 solids, 7 CAD faces, 584
    triangles -- the merged surface reports 180 edges used more than twice,
    180 non-manifold edges and 90 duplicate triangles; each body on its own
    reports nothing at all, 176 and 408 triangles with every edge used exactly
    twice. `surface_not_closed` is fatal to Gmsh, so the Gmsh route refused
    the one kind of geometry the campaign exists to mesh, with "No
    acknowledgement changes that" -- while `touching_shells`, in the same
    report, already said the shared face "is an interface between named
    regions, not a defect".

    The question a mesher needs answered is not whether the union closes; it
    is whether each region does, because that is the volume Gmsh fills and
    the cellZone snappy names. So that is what this counts, and it counts the
    regions that do *not* close, leaving a real hole in one body reported as
    one region rather than hidden in a merged total.

    The finding is only ``evaluated`` when the regions between them account
    for every triangle of the surface. Short of that the merged faults are
    not explained by the regions closing, and nothing may be concluded from
    them -- which is exactly the guard :func:`classify` leans on.
    """
    per_region, open_regions = [], []
    covered = 0
    for name, cell_ids in region_cells.items():
        cell_ids = list(cell_ids)
        uses = _edge_use_census(polydata, cell_ids)
        unclosed = [count for count in uses.values() if count != 2]
        covered += len(cell_ids)
        per_region.append({'region': str(name), 'triangles': len(cell_ids),
                           'unclosed_edges': len(unclosed)})
        if unclosed:
            open_regions.append(str(name))
    total = int(polydata.GetNumberOfCells())
    complete = bool(region_cells) and covered == total
    if open_regions:
        message = (f'{count_text(len(open_regions), "region")} does not bound '
                   f'a volume: {", ".join(sorted(open_regions))}.')
    elif complete:
        message = (f'Each of the {len(region_cells)} regions bounds a volume '
                   f'on its own, so where they meet the shared face is an '
                   f'interface and not a hole.')
    else:
        message = (f'{covered:,} of {count_text(total, "triangle")} belong to '
                   f'a region, so the regions do not account for the whole '
                   f'surface.')
    return Finding(
        'open_region_shells', len(open_regions),
        Severity.ERROR if open_regions else Severity.OK, message,
        repairable_by=('tess.fill_holes',) if open_regions else (),
        evaluated=complete,
        engine_impact={
            'gmsh': 'Gmsh fills the volume each region bounds, so a region '
                    'that bounds none is refused — and one that does is not.',
            'snappy': 'Each closed region is a cellZone; a region that does '
                      'not close leaks into its neighbour.'},
        details={'regions': len(region_cells), 'covered_cells': covered,
                 'total_cells': total, 'covers_every_triangle': complete,
                 'per_region': per_region[:50]})


def non_manifold_edges(polydata) -> Finding:
    output = _feature_output(polydata, non_manifold=True)
    count = int(output.GetNumberOfCells())
    incidence = defaultdict(list)
    for face_id in range(polydata.GetNumberOfCells()):
        cell = polydata.GetCell(face_id)
        ids = [cell.GetPointId(i) for i in range(cell.GetNumberOfPoints())]
        for start, end in zip(ids, ids[1:] + ids[:1]):
            incidence[tuple(sorted((start, end)))].append(face_id)
    edge_faces = [{'point_ids': list(edge), 'face_ids': faces[:50]}
                  for edge, faces in incidence.items() if len(faces) > 2]
    repairs = _shared_edge_repairs(polydata, count)
    return Finding(
        'non_manifold_edges', count,
        Severity.OK if count == 0 else
        Severity.ERROR if repairs else Severity.WARNING,
        'No non-manifold edges.' if count == 0 else
        f'{count_text(count, "non-manifold edge")}; region selection may be '
        'ambiguous.',
        _samples(output), repairable_by=repairs,
        engine_impact={'snappy': 'Non-manifold edges can leak or split regions.'},
        details={'edge_faces': edge_faces[:50]})


def dropped_facets(polydata, source_file=None) -> Finding:
    """Triangles the file has that the surface being graded does not.

    DP-44. ``vtkSTLReader`` merges coincident points on load, and merging
    collapses a zero-area triangle into nothing -- silently. Every other check
    in this module runs on what survived that, while the artifact staged for
    OpenFOAM can be the file unchanged, so a surface can read watertight,
    score 100 and be rated ready while the mesher chokes on triangles no check
    was ever shown. MEASURED on ``cad/filleted_manifold.stl``: 7436 facets in
    the file, 7424 after the read, and the 12 are exactly the zero-area
    triangles ``surfaceCheck`` calls illegal on the same bytes.

    Counting the file is the only way to see them, so this check needs the
    path and reports ``evaluated=False`` without one rather than answering
    zero.
    """
    from foammesh.core.geometry.importers.stl_importer import facet_count

    declared = facet_count(source_file) if source_file else None
    kept = int(polydata.GetNumberOfCells())
    if declared is None:
        return Finding(
            'dropped_facets', 0, Severity.OK,
            'Not checked: the surface was not graded against a file.',
            evaluated=False)
    count = max(0, declared - kept)
    return Finding(
        'dropped_facets', count, Severity.OK if count == 0 else Severity.ERROR,
        'Every facet in the file survived the read.' if count == 0 else
        f'{count:,} of {count_text(declared, "facet")} in the file '
        f'{agreeing(count, "collapses", "collapse")} when coincident points '
        'are welded; the mesher reads the file, not '
        'the welded copy.',
        repairable_by=() if count == 0 else ('tess.weld',),
        engine_impact=None if count == 0 else {
            'gmsh': 'Refuses a surface carrying degenerate triangles.',
            'snappy': 'Tolerates them, so the two engines disagree about one file.'},
        details={'declared': declared, 'read': kept,
                 'source_file': str(source_file)})


def duplicate_points(polydata) -> Finding:
    clean = vtkCleanPolyData()
    clean.SetInputData(polydata)
    clean.ToleranceIsAbsoluteOn()
    clean.SetAbsoluteTolerance(max(_diag(polydata) * 1e-6, 1e-15))
    clean.PointMergingOn()
    clean.Update()
    referenced = {polydata.GetCell(cell_id).GetPointId(index)
                  for cell_id in range(polydata.GetNumberOfCells())
                  for index in range(polydata.GetCell(cell_id).GetNumberOfPoints())}
    count = max(0, int(len(referenced) - clean.GetOutput().GetNumberOfPoints()))
    return Finding(
        'duplicate_points', count, Severity.OK if count == 0 else Severity.WARNING,
        'No duplicate/coincident points.' if count == 0 else
        f'{count_text(count, "coincident point")}; weld recommended.',
        repairable_by=('tess.weld',),
        engine_impact={'snappy': 'Coincident points can create degenerate triangles.'})


def triangle_quality(polydata) -> list[Finding]:
    diagonal = max(_diag(polydata), 1e-30)
    area_limit = (1e-8 * diagonal) ** 2
    triples: Counter[tuple[int, int, int]] = Counter()
    degenerate, needles = [], []
    for cell_id in range(polydata.GetNumberOfCells()):
        cell = polydata.GetCell(cell_id)
        if cell.GetNumberOfPoints() != 3:
            continue
        ids = tuple(cell.GetPointId(i) for i in range(3))
        triples[tuple(sorted(ids))] += 1
        a, b, c = (polydata.GetPoint(i) for i in ids)
        lengths = (_distance(a, b), _distance(b, c), _distance(c, a))
        area = _triangle_area(a, b, c)
        if area < area_limit:
            degenerate.append(_centroid(a, b, c))
        elif max(lengths) / max(min(lengths), 1e-30) > 1000:
            needles.append(_centroid(a, b, c))
    duplicate_count = sum(count - 1 for count in triples.values() if count > 1)
    threshold = max(1, int(polydata.GetNumberOfCells() * .01))
    return [
        Finding('duplicate_triangles', duplicate_count,
                Severity.ERROR if duplicate_count > threshold else
                (Severity.WARNING if duplicate_count else Severity.OK),
                f'{count_text(duplicate_count, "duplicate triangle")}.',
                repairable_by=('tess.dedupe',),
                engine_impact={'snappy': 'Duplicate facets create ambiguous surface ownership.'}),
        Finding('degenerate_triangles', len(degenerate),
                Severity.ERROR if len(degenerate) > threshold else
                (Severity.WARNING if degenerate else Severity.OK),
                f'{count_text(len(degenerate), "zero/near-zero-area triangle")}.',
                tuple(degenerate[:50]),
                math.sqrt(area_limit), 'm', ('tess.dedupe',),
                {'snappy': 'Degenerate facets destabilize feature extraction.'}),
        # DP-9376. Never an error: a long thin triangle is no fault that
        # stops a mesher, and Proceed said there was nothing to fix.
        Finding('needle_triangles', len(needles),
                Severity.WARNING if needles else Severity.OK,
                f'{count_text(len(needles), "needle triangle")} with aspect '
                'ratio above 1000.',
                tuple(needles[:50]), repairable_by=('tess.collapse_slivers',),
                engine_impact={'snappy': 'Needle facets produce noisy surface normals.'}),
    ]


def _orientation_sentence(disagreements: int, inward: bool) -> str:
    """What is wrong with the winding, in the order a reader can act on.

    DP-83. The old sentence was the disagreement count followed by the
    inside-out clause, so a surface whose triangles all agree with each other
    and all point the wrong way read "0 inconsistent shared edge(s); closed
    surface is inside-out." beside an error verdict -- MEASURED on the wrapped
    `annulus_shell` rev2. A count of zero opening an error is a reader's first
    reason to distrust the whole report: the two readings are independent, so
    they are said independently.
    """
    if not disagreements and not inward:
        return 'Triangle winding is consistent and outward.'
    if not disagreements:
        return ('Triangle winding is consistent, and the whole closed surface '
                'is wound inside-out: every normal points into the solid.')
    if not inward:
        return f'{count_text(disagreements, "inconsistent shared edge")}.'
    return (f'{count_text(disagreements, "inconsistent shared edge")}, and '
            f'the closed surface is wound inside-out.')


def orientation(polydata) -> Finding:
    """Two independent readings of the winding: does it agree, and which way.

    DP-400. The severity used to rest on the second reading alone, so a
    closed surface wound two ways at once was a warning while a closed
    surface wound consistently the wrong way was an error -- the opposite
    order to what each costs. Gmsh reorients a discrete surface that bounds a
    volume, and the shell topology records the global sign either way, so a
    uniformly inward winding survives the run; a winding that disagrees with
    itself does not, because one direction is recorded for the whole shell
    and the boundary layer follows it. MEASURED on `heated_duct.stl`, whose
    44 triangles are closed and enclose a positive volume and whose z = 0 cap
    of 14 is wound inside-out: the layer grew up into the solid, and the
    published mesh carried 342 faces with both their cells on the same side,
    which checkMesh read as 342 open cells. Both readings are errors now.
    """
    edge_directions: defaultdict[tuple[int, int], list[tuple[int, int]]] = defaultdict(list)
    signed_volume = area = 0.0
    for cell_id in range(polydata.GetNumberOfCells()):
        cell = polydata.GetCell(cell_id)
        if cell.GetNumberOfPoints() != 3:
            continue
        ids = [cell.GetPointId(i) for i in range(3)]
        points = [polydata.GetPoint(i) for i in ids]
        signed_volume += _dot(points[0], _cross(points[1], points[2])) / 6.0
        area += math.hypot(*_cross(
            *([a - b for a, b in zip(points[corner], points[0])]
              for corner in (1, 2)))) / 2.0
        for start, end in zip(ids, ids[1:] + ids[:1]):
            edge_directions[tuple(sorted((start, end)))].append((start, end))
    disagreements = sum(1 for values in edge_directions.values()
                        if len(values) == 2 and values[0] == values[1])
    closed = is_watertight(polydata)
    inward = closed and signed_volume < 0
    count = disagreements + int(inward)
    # An open surface bounds no volume, so a disagreement on one is a repair
    # to offer rather than a run to stop; on a closed one it is the run.
    severity = (Severity.ERROR if inward or (closed and disagreements)
                else Severity.WARNING if count else Severity.OK)
    impact = {'snappy': 'Inconsistent normals impair inside/outside classification.'}
    details = _enclosed(polydata, edge_directions, signed_volume, area)
    if closed and disagreements:
        # DP-9143. MEASURED on `heated_duct.stl`: Gmsh refuses such a surface
        # in the run, with layers and without. One wound inward all over, and
        # an open one, it meshes or refuses for another reason.
        impact['gmsh'] = ('Gmsh cannot mesh a closed surface whose faces are '
                          'wound two ways: apply "Point every triangle the '
                          'same way" on the Repair tab.')
        details = {**(details or {}), 'wound_two_ways': True}
    return Finding(
        'inconsistent_orientation', count, severity,
        _orientation_sentence(disagreements, inward),
        repairable_by=('tess.orient',), engine_impact=impact, details=details)


def _enclosed(polydata, edges, volume, area) -> dict | None:
    """DP-8967. The volume and area of a surface that closes (each edge run
    as often one way as the other, so bodies that touch count as well), and
    the size it had, for the automatic base cell (`core/mesh/body_bore`)."""
    if not edges or not area > 0.0 or not volume or any(
            2 * runs.count(runs[0]) != len(runs) for runs in edges.values()):
        return None
    return {'enclosed': {'volume': abs(volume), 'area': area,
                         'diagonal': _diag(polydata)}}


#: A loose piece with fewer triangles than this, or with less than this part of
#: the whole area, may be a stray one. The check and the repair ask alike.
STRAY_CELLS = 10
STRAY_AREA = 1e-6

#: The field array of a surface whose pieces got their names from FoamMesh, not
#: from the file: such a name does not say that the piece is meant.
UNNAMED_PIECES = 'unnamedPieces'


def stray_pieces(polydata, cells, areas, piece_of_cell, *,
                 min_cells: int = STRAY_CELLS,
                 min_area_frac: float = STRAY_AREA) -> list[int]:
    """The pieces of *polydata* that are stray: small, open and no surface of
    their own.

    DP-9466. A closed part, or the whole of a surface the file names, was
    dropped for having few triangles: a wedge, a tetrahedron, a flat baffle.
    *cells* and *areas* are those of each piece, *piece_of_cell* the piece
    each triangle is in.
    """
    import numpy as np
    from vtkmodules.util.numpy_support import vtk_to_numpy

    cells, areas = np.asarray(cells), np.asarray(areas, dtype=float)
    whole = float(areas.sum())
    small = np.flatnonzero((cells > 0) & (
        (cells < int(min_cells)) | (areas < whole * float(min_area_frac))))
    if not len(small):
        return []
    piece_of_cell = np.asarray(piece_of_cell)
    is_small = np.zeros(len(cells), dtype=bool)
    is_small[small] = True
    looked_at = np.flatnonzero(is_small[piece_of_cell])
    edges = defaultdict(Counter)
    for cell_id in looked_at.tolist():
        cell = polydata.GetCell(cell_id)
        ids = [cell.GetPointId(i) for i in range(cell.GetNumberOfPoints())]
        edges[int(piece_of_cell[cell_id])].update(
            tuple(sorted(edge)) for edge in zip(ids, ids[1:] + ids[:1]))
    stray = [int(piece) for piece in small
             if any(used % 2 for used in edges[int(piece)].values())]
    faces = polydata.GetCellData().GetArray('cadFaceId')
    if faces is not None and not polydata.GetFieldData().HasArray(
            UNNAMED_PIECES):
        named, face = np.unique(vtk_to_numpy(faces), return_inverse=True)
        first = np.zeros(len(named), dtype=int)
        first[face] = piece_of_cell
        in_one = np.ones(len(named), dtype=bool)
        in_one[face[first[face] != piece_of_cell]] = False
        meant = set(first[in_one].tolist())
        stray = [piece for piece in stray if piece not in meant]
    if stray and len(stray) == int((cells > 0).sum()):
        # DP-8389. Stray is what lies beside a larger piece. A wall of two
        # triangles was a fragment, and the repair took all of it away.
        stray.remove(max(stray, key=lambda piece: (
            areas[piece], cells[piece])))
    if stray and areas[stray].sum() > whole / 2:
        # A surface in loose pieces: the pieces are the surface.
        return []
    return stray


def shells_and_fragments(polydata) -> Finding:
    connectivity = vtkPolyDataConnectivityFilter()
    connectivity.SetInputData(polydata)
    connectivity.SetExtractionModeToAllRegions()
    # DP-1161. Each shell used to be extracted again with its own
    # SpecifiedRegions pass over the whole surface, so S shells cost S full
    # passes: 8000 separate cubes took 74 s here. The coloured pass already
    # says which shell every point is in, so the counts and areas are read off
    # it in one go, summed in the same cell order the extraction used.
    connectivity.ColorRegionsOn()
    connectivity.Update()
    regions = int(connectivity.GetNumberOfExtractedRegions())
    cells, areas = _shell_cells_and_areas(connectivity, regions)
    sizes, region_metrics = [], []
    for region in range(regions):
        cell_count = int(cells[region])
        area = areas[region]
        sizes.append(cell_count)
        region_metrics.append({'region_id': region, 'cells': cell_count, 'area': area})
    stray = stray_pieces(connectivity.GetOutput(), cells, areas,
                         _shell_of_each_cell(connectivity)) if regions else []
    fragments = len(stray)
    return Finding(
        'small_fragments', fragments,
        Severity.WARNING if fragments else (Severity.INFO if regions > 1 else Severity.OK),
        f'{count_text(regions, "disconnected shell")}; '
        f'{count_text(fragments, "small fragment")}.',
        # DP-223. `sizes` holds cell counts, so this row is a count and
        # printing it under a heading that reads as a length was a lie.
        characteristic_size=float(min(sizes)) if sizes else None,
        characteristic_unit='cells',
        repairable_by=('tess.drop_fragments',) if fragments else (),
        engine_impact={'snappy': 'Small disconnected shells can create unwanted refinement.'},
        details={'regions': region_metrics, 'stray': stray})


def _shell_of_each_cell(connectivity):
    """The shell each cell of a coloured connectivity pass is in."""
    import numpy as np
    from vtkmodules.util.numpy_support import vtk_to_numpy

    surface = connectivity.GetOutput()
    of_point = vtk_to_numpy(surface.GetPointData().GetArray('RegionId'))
    parts = []
    for getter in ('GetVerts', 'GetLines', 'GetPolys', 'GetStrips'):
        kind = getattr(surface, getter)()
        if kind is not None and kind.GetNumberOfCells():
            first = vtk_to_numpy(kind.GetOffsetsArray())[:-1]
            corners = vtk_to_numpy(kind.GetConnectivityArray())
            parts.append(of_point[corners[first]])
    return (np.concatenate(parts).astype(int) if parts
            else np.zeros(0, dtype=int))


def _shell_cells_and_areas(connectivity, regions: int):
    """Cells and triangle area of each shell of a coloured connectivity pass.

    The same numbers the per-shell extraction gave: every cell counts, and
    every cell with exactly three points adds its triangle area, taken in the
    order that extraction visited them (verts, lines, polys, strips, each in
    input order) so the float sums come out bit for bit the same (DP-1161).
    """
    import numpy as np
    from vtkmodules.util.numpy_support import vtk_to_numpy

    surface = connectivity.GetOutput()
    cells = np.zeros(regions, dtype=np.int64)
    areas: list = [0] * regions
    points = surface.GetPoints()
    named = surface.GetPointData().GetArray('RegionId')
    if regions == 0 or points is None or named is None:
        return cells, areas
    coordinates = vtk_to_numpy(points.GetData()).astype(float)
    point_region = vtk_to_numpy(named).astype(np.int64)
    triangle_region, triangle_corners = [], []
    for getter in ('GetVerts', 'GetLines', 'GetPolys', 'GetStrips'):
        kind = getattr(surface, getter)()
        if kind is None or kind.GetNumberOfCells() == 0:
            continue
        offsets = vtk_to_numpy(kind.GetOffsetsArray()).astype(np.int64)
        corners = vtk_to_numpy(kind.GetConnectivityArray()).astype(np.int64)
        lengths = np.diff(offsets)
        filled = lengths > 0
        region = np.full(lengths.size, -1, dtype=np.int64)
        region[filled] = point_region[corners[offsets[:-1][filled]]]
        known = (region >= 0) & (region < regions)
        cells += np.bincount(region[known], minlength=regions)
        three = known & (lengths == 3)
        starts = offsets[:-1][three]
        triangle_region.append(region[three])
        triangle_corners.append(np.stack(
            (corners[starts], corners[starts + 1], corners[starts + 2]), axis=1))
    if triangle_region:
        region = np.concatenate(triangle_region)
        corners = np.concatenate(triangle_corners)
        a, b, c = (coordinates[corners[:, i]] for i in range(3))
        u, v = b - a, c - a
        x = u[:, 1] * v[:, 2] - u[:, 2] * v[:, 1]
        y = u[:, 2] * v[:, 0] - u[:, 0] * v[:, 2]
        z = u[:, 0] * v[:, 1] - u[:, 1] * v[:, 0]
        area = .5 * np.sqrt(x * x + y * y + z * z)
        total = np.bincount(region, weights=area, minlength=regions)
        present = np.bincount(region, minlength=regions) > 0
        areas = [float(total[i]) if present[i] else 0 for i in range(regions)]
    return cells, areas


def unit_sanity(polydata) -> Finding:
    diagonal = _diag(polydata)
    suspicious = diagonal > 0 and (diagonal < .001 or diagonal > 10000.0)
    return Finding(
        'unit_scale', int(suspicious), Severity.WARNING if suspicious else Severity.OK,
        f'Bounding-box diagonal {diagonal:.6g} model units' +
        (' suggests a possible unit mismatch.' if suspicious else ' is within sanity limits.'),
        characteristic_size=diagonal, characteristic_unit='m',
        engine_impact={'snappy': 'A unit mismatch makes cell-size controls misleading.'})


#: DP-684. How far off one plane a surface may lie, as a fraction of its
#: bounding-box diagonal, and still be a section. Tessellated STEP planes sit
#: on their plane to round-off; anything with real thickness is far above this.
PLANAR_TOLERANCE = 1e-6


def planar_section(polydata) -> Finding:
    """Whether every point of the surface lies on one plane (DP-684).

    Such a surface bounds no volume and never can, so being open is not a
    fault in it: it is what a section is. Gmsh meshes it in 2D or
    axisymmetric mode, and the grader needs to know that before it calls
    the section's own outline fatal. The plane is fitted rather than read off
    the bounding box, because a section need not lie on a coordinate plane.
    """
    import numpy
    from vtkmodules.util.numpy_support import vtk_to_numpy

    diagonal = _diag(polydata)
    planar, normal = False, None
    points = polydata.GetPoints()
    if points is not None and polydata.GetNumberOfPoints() >= 3 and diagonal > 0:
        coordinates = vtk_to_numpy(points.GetData()).astype(float)
        centred = coordinates - coordinates.mean(axis=0)
        _u, spread, axes = numpy.linalg.svd(centred, full_matrices=False)
        # the smallest singular value is the RMS distance off the best plane
        # times sqrt(n); the largest point distance is the honest bound
        normal = axes[-1]
        off_plane = float(numpy.abs(centred @ normal).max())
        planar = off_plane <= PLANAR_TOLERANCE * diagonal and spread[1] > 0
    return Finding(
        'planar_section', int(planar), Severity.INFO if planar else Severity.OK,
        ('Every point lies on one plane, so this is a flat section and bounds '
         'no volume. It can only be meshed by Gmsh in 2D or axisymmetric '
         'mode, set on Generate mesh; snappy cannot mesh it.') if planar else
        'The surface is not a single planar section.',
        details=({'normal': [float(value) for value in normal]}
                 if planar else None),
        engine_impact=({'gmsh': 'Meshed as a section in 2D or axisymmetric '
                                'mode; a 3D run refuses it.',
                        'snappy': 'A planar surface encloses no cells.'}
                       if planar else None))


def _why_not_closed(polydata, closure=None) -> str:
    """What stopped the surface closing, in the words `surface_not_closed`
    already used for it.

    DP-408, and DP-366's mistake seen from the other side. `IsSurfaceClosed`
    wants every edge used by exactly two triangles, so an edge used by one
    fails it and an edge used by three fails it just as hard -- and this
    check called both of them "the surface is open". A doubled sheet or a
    fin is not a hole, and a user sent looking for a hole there is none of
    will not find one. `annulus_shell`, DP-366's own case, is exactly that
    surface: 168 edges used four times and not one used once.

    So the reading comes from the edge-use census rather than from
    `vtkFeatureEdges`, which is where DP-366 found the categories that do
    not add up to closure, and it comes from the caller when the caller has
    already taken it -- `check_all` runs `surface_not_closed` in the same
    pass. Reusing that finding is also what keeps the two sentences from
    disagreeing about the same surface.
    """
    if closure is None:
        closure = surface_not_closed(polydata)
    details = closure.details or {}
    boundary = int(details.get('edges_with_one_triangle') or 0)
    shared = int(details.get('edges_with_more_than_two') or 0)
    parts = []
    if boundary:
        parts.append(f'{count_text(boundary, "edge")} with one triangle')
    if shared:
        parts.append(f'{count_text(shared, "edge")} with more than two')
    if not parts:
        # Every edge used twice and VTK still refused it. That is a real
        # state -- two shells nested, an inside-out orientation -- and the
        # honest thing is to claim no reading rather than invent one.
        return 'the surface does not close'
    return 'the surface has ' + ' and '.join(parts)


def fluid_seed(polydata, closure=None) -> Finding:
    if not is_watertight(polydata):
        return Finding(
            'fluid_seed', 0, Severity.INFO,
            'Internal seed search not evaluated: '
            + _why_not_closed(polydata, closure)
            + ', so there is no inside to seed.',
            evaluated=False,
            engine_impact={'snappy': 'locationInMesh must be supplied for internal meshing.'})
    bounds = polydata.GetBounds()
    center = tuple((bounds[i * 2] + bounds[i * 2 + 1]) / 2 for i in range(3))
    points = vtkPolyData()
    from vtkmodules.vtkCommonCore import vtkPoints
    candidates = vtkPoints()
    candidate_values = [center]
    # Deterministic bbox jitter catches off-centre cavities while staying
    # comfortably away from the surface at 20/50/80 percent positions.
    for fx in (.2, .5, .8):
        for fy in (.2, .5, .8):
            for fz in (.2, .5, .8):
                point = (bounds[0] + fx * (bounds[1] - bounds[0]),
                         bounds[2] + fy * (bounds[3] - bounds[2]),
                         bounds[4] + fz * (bounds[5] - bounds[4]))
                if point not in candidate_values:
                    candidate_values.append(point)
    for candidate in candidate_values:
        candidates.InsertNextPoint(candidate)
    points.SetPoints(candidates)
    enclosed = vtkSelectEnclosedPoints()
    enclosed.SetInputData(points)
    enclosed.SetSurfaceData(polydata)
    enclosed.Update()
    working = next((candidate_values[i] for i in range(len(candidate_values))
                    if enclosed.IsInside(i)), None)
    searched = working is None
    if searched:
        # DP-8958. A thin bent body misses every one of them.
        from foammesh.core.geometry.clear_point import inside_point
        working = (inside_point(polydata) or (None,))[0]
    found = working is not None
    return Finding(
        'fluid_seed', 0 if found else 1, Severity.OK if found else Severity.ERROR,
        'A robust interior seed was found.' if found else 'No interior fluid seed was found.',
        (working,) if working else (), repairable_by=(),
        engine_impact={'snappy': 'Internal meshing requires a valid locationInMesh seed.'},
        details={'candidates_tested': len(candidate_values),
                 'working_seed': list(working) if working else None,
                 **({'searched': True} if searched and found else {})})


def _within_shell_intersections(polydata, budget, *, sample_limit: int = 50):
    """Triangles of one shell that cross each other, under a budget.

    DP-435. This half of ``self_intersections`` was never written. A surface
    with fewer than two shells short-circuited to ``evaluated=False`` with
    "within-shell intersections not evaluated", and a surface with more than
    one got the between-shell half only -- so across 116 readiness blocks in
    the campaign, not one had its triangles checked for crossing each other.
    A skin that crosses itself is one of the standard reasons snappy leaks
    through a castellation and Gmsh refuses a volume.

    Three stages, and the order is the whole performance story. A bin tree
    over every triangle answers "whose bounds could reach mine"; numpy then
    throws out the candidates whose boxes do not actually overlap and the
    ones sharing a vertex, which is most of them; and only what survives
    reaches ``vtkTriangle::TrianglesIntersect``, which is the geometry
    predicate and stays VTK's rather than hand-rolled here.

    MEASURED, sphere skins on this machine: 79,200 triangles in 3.3 s and
    403,200 in 37.4 s. A per-candidate Python loop over the same inputs ran
    at roughly 500 triangles a second and could not finish either. The bin
    count matters as much as the pruning: left automatic the tree used
    19x19x19 bins and handed back 224 candidates per triangle, against 32
    at ``SetNumberOfCellsPerNode(4)``.

    Pairs that share a vertex are skipped -- neighbouring triangles touch by
    construction and reporting that would drown the real finding.

    Returns ``(count, locations, tested)``, or ``None`` when the budget was
    spent first, so the caller can say how far it got rather than guess.
    """
    import numpy as np
    from vtkmodules.util.numpy_support import vtk_to_numpy
    from vtkmodules.vtkCommonCore import vtkIdList
    from vtkmodules.vtkCommonDataModel import vtkStaticCellLocator, vtkTriangle

    from .budget import BudgetExceeded, Cancelled, within_shell_workload

    polys = polydata.GetPolys()
    cells = int(polydata.GetNumberOfCells())
    if cells < 2 or polys is None or polys.GetNumberOfCells() != cells:
        return 0, [], cells

    offsets = vtk_to_numpy(polys.GetOffsetsArray())
    if offsets.size != cells + 1 or not np.all(np.diff(offsets) == 3):
        # Not a pure triangle soup. The tessellation the diagnostics run on
        # always is; saying so beats quietly reshaping a quad into nonsense.
        return 0, [], cells

    corners = vtk_to_numpy(polys.GetConnectivityArray()).reshape(-1, 3)
    points = vtk_to_numpy(polydata.GetPoints().GetData()).astype(float)
    triangles = points[corners]
    lower = triangles.min(axis=1)
    upper = triangles.max(axis=1)

    # DP-9277. Triangles sorted along the axis they are shortest in have few
    # that start inside each one's extent: a wing drawn as long slivers got
    # 400 candidates a triangle from the bins, and 11 this way.
    sweep = None
    for axis in range(3):
        order = np.argsort(lower[:, axis], kind='stable')
        ends = np.searchsorted(lower[order, axis], upper[order, axis], 'right')
        total = int((ends - np.arange(cells) - 1).sum())
        if sweep is None or total < sweep[0]:
            sweep = (total, order, ends)
    swept = sweep[0] <= 64 * cells
    if not swept:
        locator = vtkStaticCellLocator()
        # Left automatic this is the difference between 32 candidates a
        # triangle and 224, the difference between minutes and half an hour.
        locator.SetNumberOfCellsPerNode(4)
        locator.SetDataSet(polydata)
        locator.BuildLocator()
        neighbours = vtkIdList()
        bounds = [0.0] * 6

    crossing: list[tuple] = []

    for step in range(cells):
        if step % 256 == 0:
            progress = f'{step:,} of {cells:,} triangles'
            try:
                budget.check_in(progress=progress)
            except (BudgetExceeded, Cancelled):
                return None
            budget.observe(within_shell_workload(cells, step))
            budget.report(progress, step / max(cells, 1))

        if swept:
            index = int(sweep[1][step])
            candidates = sweep[1][step + 1:sweep[2][step]]
        else:
            index = step
            polydata.GetCellBounds(index, bounds)
            locator.FindCellsWithinBounds(bounds, neighbours)
            total = neighbours.GetNumberOfIds()
            if total < 2:
                continue
            candidates = np.fromiter(
                (neighbours.GetId(slot) for slot in range(total)),
                dtype=np.int64, count=total)
            # Each pair is looked at once, from its lower index.
            candidates = candidates[candidates > index]
        if candidates.size == 0:
            continue
        # A bin is coarser than a bounding box; this is the exact overlap.
        candidates = candidates[
            np.all(lower[candidates] <= upper[index], axis=1)
            & np.all(upper[candidates] >= lower[index], axis=1)]
        if candidates.size == 0:
            continue
        mine = corners[index]
        touching = (corners[candidates][:, :, None] == mine[None, None, :]
                    ).any(axis=(1, 2))
        candidates = candidates[~touching]
        if candidates.size == 0:
            continue

        for candidate in candidates:
            first, second = sorted((index, int(candidate)))
            left, right = triangles[first], triangles[second]
            if (vtkTriangle.TrianglesIntersect(left[0], left[1], left[2],
                                               right[0], right[1], right[2])
                    and _crossing_confirmed(left, right)):
                crossing.append((first, second))
    # in the order of the triangles, whichever way they were gone through
    crossing.sort()
    locations = [tuple(float(value) for value in triangles[first].mean(axis=0))
                 for first, _second in crossing[:sample_limit]]
    return len(crossing), locations, cells


def _crossing_confirmed(left, right) -> bool:
    """Whether two triangles VTK says cross do more than touch in roundoff.

    DP-7120. ``vtkTriangle::TrianglesIntersect`` decides on the signs of
    the vertices' distances to the other plane, and a vertex that lies *on*
    that plane gets a sign from its last bit. MEASURED on a wrap of
    slit_box.stl: two triangles of the 45-degree chamfer a binary contour
    leaves at a box corner lie in one plane (distances 1e-22 and 7e-12),
    apart by half a triangle within it, and VTK called them crossing; with
    the coordinates rounded to eight digits it did not. That one pair made
    every such wrap "wrap recommended". A pair is kept as crossing unless,
    within a millionth of its size, one triangle lies wholly on one side of
    the other's plane (they can touch, not cross), or both lie in one plane
    and an edge of either separates them there.
    """
    import numpy as np

    left = np.asarray(left, dtype=float)
    right = np.asarray(right, dtype=float)
    both = np.vstack((left, right))
    edges = np.vstack([np.roll(item, -1, axis=0) - item
                       for item in (left, right)])
    scale = max(float(np.abs(both).max()),
                float(np.linalg.norm(edges, axis=1).max()))
    eps = 1e-6 * scale

    def distances(triangle, other):
        normal = np.cross(triangle[1] - triangle[0], triangle[2] - triangle[0])
        size = float(np.linalg.norm(normal))
        if size == 0.0:
            return None, None
        normal = normal / size
        return (other - triangle[0]) @ normal, normal

    to_left, normal = distances(left, right)
    to_right, _ = distances(right, left)
    if to_left is None or to_right is None:
        return True
    if np.all(np.abs(to_left) <= eps) and np.all(np.abs(to_right) <= eps):
        for triangle in (left, right):
            for edge in np.roll(triangle, -1, axis=0) - triangle:
                axis = np.cross(normal, edge)
                a, b = left @ axis, right @ axis
                reach = eps * float(np.linalg.norm(axis))
                if a.max() < b.min() - reach or b.max() < a.min() - reach:
                    return False
        return True
    for values in (to_left, to_right):
        if np.all(values >= -eps) or np.all(values <= eps):
            return False
    return True


def _triangle_corners(polydata):
    """The triangles of *polydata* as an ``(n, 3, 3)`` array, or ``None``
    when it holds anything else."""
    import numpy as np
    from vtkmodules.util.numpy_support import vtk_to_numpy

    polys = polydata.GetPolys()
    cells = int(polydata.GetNumberOfCells())
    if not cells or polys is None or polys.GetNumberOfCells() != cells:
        return None
    offsets = vtk_to_numpy(polys.GetOffsetsArray())
    if not np.all(np.diff(offsets) == 3):
        return None
    points = vtk_to_numpy(polydata.GetPoints().GetData()).astype(float)
    return points[vtk_to_numpy(polys.GetConnectivityArray()).reshape(-1, 3)]


def _near_pairs(first, second, surface, reach, budget):
    """The triangles of *first* and of *second* (whose surface is *surface*)
    whose boxes meet within *reach*, as two index arrays, a part at a time."""
    import numpy as np
    from vtkmodules.vtkCommonCore import vtkIdList
    from vtkmodules.vtkCommonDataModel import vtkStaticCellLocator

    low, high = first.min(axis=1) - reach, first.max(axis=1) + reach
    other_low, other_high = second.min(axis=1), second.max(axis=1)
    near = np.flatnonzero(
        np.all(low <= other_high.max(axis=0), axis=1)
        & np.all(high >= other_low.min(axis=0), axis=1))
    locator = vtkStaticCellLocator()
    locator.SetNumberOfCellsPerNode(4)
    locator.SetDataSet(surface)
    locator.BuildLocator()
    found = vtkIdList()
    ones, others, held = [], [], 0
    for index in near:
        bounds = np.stack((low[index], high[index]), 1).ravel()
        locator.FindCellsWithinBounds(bounds, found)
        ids = np.fromiter((found.GetId(slot) for slot in
                           range(found.GetNumberOfIds())), dtype=np.int64)
        ids = ids[np.all(other_low[ids] <= high[index], axis=1)
                  & np.all(other_high[ids] >= low[index], axis=1)]
        ones.append(np.full(ids.size, index))
        others.append(ids)
        held += ids.size
        if held >= 50_000:
            budget.check_in(progress='the walls of two shells that touch')
            yield np.concatenate(ones), np.concatenate(others)
            ones, others, held = [], [], 0
    if held:
        yield np.concatenate(ones), np.concatenate(others)


def _shared_length(first, second):
    """How long the line is that each triangle of *first* shares with its
    own of *second*, when each has corners on both sides of the other. No
    length: an edge of one only meets an edge of the other in a point."""
    import numpy as np

    normals = [np.cross(item[:, 1] - item[:, 0], item[:, 2] - item[:, 0])
               for item in (first, second)]
    line = np.cross(*normals)
    line /= np.maximum(np.linalg.norm(line, axis=1), 1e-300)[:, None]
    ends = []
    for one, other, normal in ((first, second, normals[1]),
                               (second, first, normals[0])):
        away = np.einsum('ijk,ik->ij', one - other[:, :1], normal)
        after = np.roll(away, -1, axis=1)
        cut = (away * after <= 0) & (away != after)
        share = away / np.where(cut, away - after, 1)
        along = np.einsum('ijk,ik->ij', one - first[:, :1], line)
        at = along + share * (np.roll(along, -1, axis=1) - along)
        ends.append((np.where(cut, at, np.inf).min(axis=1),
                     np.where(cut, at, -np.inf).max(axis=1)))
    (low, high), (other_low, other_high) = ends
    return np.minimum(high, other_high) - np.maximum(low, other_low)


def _only_touch(left, right, budget) -> bool:
    """Whether two shells whose surfaces meet lie on each other and no more.

    DP-8308. The intersection filter draws a curve where a wall of one shell
    ends on a wall of the other, so a box standing on a cube was counted as
    four self-intersections and a wrap was advised, which would have melted
    the two bodies together. They cross when

    * a triangle of one passes through a triangle of the other;
    * the shells are closed and one goes on inside the other: two boxes with
      sides in common planes share volume, and every triangle of one only
      touches those of the other. One that lies whole in the other, a bed
      from wall to wall of a hall, is as two bodies side by side (DP-8447):
      it is cut out of the other (DP-8410);
    * a shell is open, has no inside, and each has triangles on both sides of
      a triangle of the other: two sheets drawn to the line they cross in.

    What cannot be read is no touch: the count stands.
    """
    from .budget import BudgetExceeded, Cancelled

    try:
        return passes_through(
            left, right, budget,
            closed=all(is_watertight(shell) for shell in (left, right))
        ) is False
    except (BudgetExceeded, Cancelled):
        return False


def passes_through(left, right, budget, *, closed=True) -> bool | None:
    """Whether two shells cross, as :func:`_only_touch` reads it; ``None``
    for a surface that is not of triangles. Only the triangles of the one that
    are where the other is are looked at. Raises when *budget* is spent."""
    import numpy as np

    from ..body_overlap import goes_on_inside, lies_inside

    first, second = _triangle_corners(left), _triangle_corners(right)
    if first is None or second is None:
        return None
    eps = 1e-6 * max(float(np.abs(first).max()), float(np.abs(second).max()))

    def sides(triangles, planes):
        """Which triangles have a corner above, and which below, the plane of
        the other of its pair; neither for a plane of no area."""
        normal = np.cross(planes[:, 1] - planes[:, 0],
                          planes[:, 2] - planes[:, 0])
        size = np.linalg.norm(normal, axis=1)
        normal /= np.where(size > 0, size, 1)[:, None]
        away = np.einsum('ijk,ik->ij', triangles - planes[:, :1], normal)
        return (away > eps).any(axis=1), (away < -eps).any(axis=1)

    meets = np.zeros(len(first), bool), np.zeros(len(second), bool)
    above = np.zeros(len(first), bool), np.zeros(len(second), bool)
    below = np.zeros(len(first), bool), np.zeros(len(second), bool)
    for one, other in _near_pairs(first, second, right, eps, budget):
        a, b = first[one], second[other]
        b_up, b_down = sides(b, a)
        a_up, a_down = sides(a, b)
        both = b_up & b_down & a_up & a_down
        if np.any(_shared_length(a[both], b[both]) > eps):
            return True
        for slot, ids, up, down in ((0, one, b_up, b_down),
                                    (1, other, a_up, a_down)):
            meets[slot][ids] = True
            above[slot][ids[up]] = True
            below[slot][ids[down]] = True
    if closed:
        if not (goes_on_inside(left, np.flatnonzero(meets[0]), right, budget)
                or goes_on_inside(right, np.flatnonzero(meets[1]), left,
                                  budget)):
            return False
        # Both ways it is the same body twice.
        return (lies_inside(left, right, budget)
                == lies_inside(right, left, budget))
    return all(np.any(above[slot] & below[slot]) for slot in (0, 1))


def _cancelled_before_pairs(count, total_pairs, region):
    """The finding for a Cancel pressed while the shells were being scanned."""
    return Finding(
        'self_intersections', 0, Severity.INFO,
        f'Not evaluated: cancelled after {region:,} of {count:,} shells.',
        evaluated=False,
        details={'cancelled': True, 'pairs_tested': 0,
                 'pairs_total': total_pairs, 'shells': count,
                 'within_shell_evaluated': False, 'within_shell': 0,
                 'triangles_tested': 0},
        engine_impact={'snappy': 'Intersecting skins can make region selection ambiguous.'})


class _ShellIndex:
    """The shells of a surface, cut out one at a time and only when asked.

    DP-1159. Built from the output of a ``ColorRegions`` connectivity filter:
    the cells of each shell are found by a stable sort on their region id, so
    a shell keeps its cells in the order the surface had them -- the order a
    ``SpecifiedRegions`` extraction gave -- and it carries only the points its
    own cells use. Sizes and bounds are numpy reductions over the whole
    surface, so neither needs any shell built.
    """

    _CELL_KINDS = (('GetVerts', 'SetVerts'), ('GetLines', 'SetLines'),
                   ('GetPolys', 'SetPolys'), ('GetStrips', 'SetStrips'))

    #: Shells kept built at once. A pair needs two, and the sweep reuses the
    #: lower one across its whole run.
    _CACHED = 16

    def __init__(self, connectivity, count):
        import numpy as np
        from vtkmodules.util.numpy_support import vtk_to_numpy

        surface = connectivity.GetOutput()
        self._count = int(count)
        points = surface.GetPoints()
        self._coordinates = (vtk_to_numpy(points.GetData()) if points is not None
                             else np.zeros((0, 3)))
        point_region = vtk_to_numpy(
            surface.GetPointData().GetArray('RegionId')).astype(np.int64)
        owner = np.full(self._coordinates.shape[0], -1, dtype=np.int64)
        sizes = np.zeros(self._count, dtype=np.int64)
        self._kinds = []
        for getter, setter in self._CELL_KINDS:
            cells = getattr(surface, getter)()
            if cells is None or cells.GetNumberOfCells() == 0:
                continue
            offsets = vtk_to_numpy(cells.GetOffsetsArray()).astype(np.int64)
            corners = vtk_to_numpy(cells.GetConnectivityArray()).astype(np.int64)
            lengths = np.diff(offsets)
            region = np.full(lengths.size, -1, dtype=np.int64)
            filled = lengths > 0
            region[filled] = point_region[corners[offsets[:-1][filled]]]
            region[(region < 0) | (region >= self._count)] = -1
            owner[corners] = np.repeat(region, lengths)
            sizes += np.bincount(region[region >= 0], minlength=self._count)
            order = np.argsort(region, kind='stable')
            edges = np.searchsorted(region[order], np.arange(self._count + 1),
                                    side='left')
            self._kinds.append((setter, offsets, corners, order, edges))
        self.sizes = sizes
        lower = np.full((self._count, 3), np.inf)
        upper = np.full((self._count, 3), -np.inf)
        used = np.flatnonzero(owner >= 0)
        if used.size:
            by_region = used[np.argsort(owner[used], kind='stable')]
            regions = owner[by_region]
            starts = np.flatnonzero(np.r_[True, regions[1:] != regions[:-1]])
            values = self._coordinates[by_region].astype(float)
            lower[regions[starts]] = np.minimum.reduceat(values, starts, axis=0)
            upper[regions[starts]] = np.maximum.reduceat(values, starts, axis=0)
        self.lower, self.upper = lower, upper
        self._cache: dict = {}

    def shell(self, region: int):
        """One shell as its own compact surface."""
        cached = self._cache.get(region)
        if cached is not None:
            return cached
        import numpy as np
        from vtkmodules.util.numpy_support import (numpy_to_vtk,
                                                   numpy_to_vtkIdTypeArray)
        from vtkmodules.vtkCommonCore import vtkPoints
        from vtkmodules.vtkCommonDataModel import vtkCellArray

        pieces = []
        for setter, offsets, corners, order, edges in self._kinds:
            chosen = order[edges[region]:edges[region + 1]]
            lengths = offsets[chosen + 1] - offsets[chosen]
            total = int(lengths.sum())
            steps = np.arange(total) - np.repeat(np.cumsum(lengths) - lengths,
                                                 lengths)
            ids = corners[np.repeat(offsets[chosen], lengths) + steps]
            pieces.append((setter, lengths, ids))
        used = np.unique(np.concatenate([ids for _, _, ids in pieces])
                         if pieces else np.zeros(0, dtype=np.int64))
        shell = vtkPolyData()
        points = vtkPoints()
        points.SetData(numpy_to_vtk(
            np.ascontiguousarray(self._coordinates[used]), deep=True))
        shell.SetPoints(points)
        for setter, lengths, ids in pieces:
            if lengths.size == 0:
                continue
            offsets = np.concatenate(([0], np.cumsum(lengths))).astype(np.int64)
            cells = vtkCellArray()
            cells.SetData(
                numpy_to_vtkIdTypeArray(offsets, deep=True),
                numpy_to_vtkIdTypeArray(
                    np.searchsorted(used, ids).astype(np.int64), deep=True))
            getattr(shell, setter)(cells)
        if len(self._cache) >= self._CACHED:
            self._cache.pop(next(iter(self._cache)))
        self._cache[region] = shell
        return shell

    def forget(self) -> None:
        self._cache.clear()

    def sweep(self) -> '_BoundsSweep':
        return _BoundsSweep(self.lower, self.upper, self.sizes)


class _BoundsSweep:
    """Shell pairs whose bounding boxes meet, without listing every pair.

    DP-1159. Sort and sweep: with the boxes ordered by their low edge on one
    axis, the only later boxes that can reach box ``p`` are the run up to the
    first one starting beyond its high edge, which ``searchsorted`` finds for
    every box at once. The axis is the one that leaves the shortest runs. The
    full three-axis overlap test then runs over each run as a numpy mask, so
    memory is one run at a time, never the pair list. Boxes that only touch
    count as meeting, so no pair that could share a point is skipped.
    """

    def __init__(self, lower, upper, sizes):
        import numpy as np

        self.lower, self.upper = lower, upper
        self.sizes = np.asarray(sizes, dtype=float)
        count = lower.shape[0]
        best = None
        for axis in range(3):
            order = np.argsort(lower[:, axis], kind='stable')
            ends = np.searchsorted(lower[order, axis], upper[order, axis],
                                   side='right')
            runs = int(np.maximum(ends - np.arange(count) - 1, 0).sum())
            if best is None or runs < best[0]:
                best = (runs, order, ends)
        _, self.order, self.ends = best

    def _run(self, position):
        import numpy as np

        index = int(self.order[position])
        others = self.order[position + 1:max(int(self.ends[position]),
                                             position + 1)]
        if others.size:
            meets = (np.all(self.lower[others] <= self.upper[index], axis=1)
                     & np.all(self.upper[others] >= self.lower[index], axis=1))
            others = others[meets]
        return index, others

    def count(self, budget):
        """How many pairs meet and their work units; stops on Cancel."""
        pairs, units = 0, 0.0
        for position in range(self.order.size):
            if position % 1024 == 0 and budget.cancelled:
                break
            index, others = self._run(position)
            pairs += int(others.size)
            units += self.sizes[index] * float(self.sizes[others].sum())
        return pairs, units

    def pairs(self, budget):
        """The meeting pairs, lowest shell first within each, made lazily."""
        import numpy as np

        for position in range(self.order.size):
            # Only Cancel is polled here. The sweep is the cheap part, already
            # run once by `count`; the allowance is spent on the pairs it
            # yields, and the caller checks in before each of those.
            if position % 1024 == 0 and budget.cancelled:
                from .budget import Cancelled

                raise Cancelled(f'{budget.check} cancelled by request')
            index, others = self._run(position)
            for other in np.sort(others):
                other = int(other)
                yield (index, other) if index < other else (other, index)


def self_intersections(polydata, *, triangle_limit: int | None = None,
                       budget=None) -> Finding:
    """Pairwise shell intersections, under a budget.

    MEASURED: this check ran for 7 h 24 min on a 37,240-triangle propeller and
    would never have returned. It used to be guarded by ``triangle_limit``
    alone, which is inverted in effect -- it exempted a 400,020-triangle model
    as "too big" while admitting the 37,240-triangle one that hung. Triangle
    count is not the cost; the products of the shell sizes are.

    ``triangle_limit`` is retained only for callers that still pass it. The
    budget is the real gate.
    """
    from .budget import (BudgetExceeded, Cancelled, DiagnosticBudget,
                         pairwise_workload, within_shell_budget)

    cells = int(polydata.GetNumberOfCells())
    if triangle_limit is not None and cells > triangle_limit:
        return Finding(
            'self_intersections', 0, Severity.INFO,
            'Self-intersection check not evaluated: triangle threshold exceeded.',
            evaluated=False,
            engine_impact={'snappy': 'Intersecting skins can make region selection ambiguous.'})
    connectivity = vtkPolyDataConnectivityFilter()
    connectivity.SetInputData(polydata)
    connectivity.SetExtractionModeToAllRegions()
    # DP-1159. The region id of every point, so each shell can be cut out on
    # its own -- and only when it is needed -- instead of copied up front.
    connectivity.ColorRegionsOn()
    connectivity.Update()
    count = int(connectivity.GetNumberOfExtractedRegions())

    # DP-435. The within-shell half, which had no implementation at all. It
    # runs whatever the shell count is: one shell that crosses itself is the
    # case the old short-circuit dismissed, and a shell in a set of four can
    # cross itself just as readily as it can cross its neighbours. With more
    # than one shell it is run per shell rather than over the whole surface,
    # or every crossing the pairwise half is about would be counted twice
    # under a name that says the opposite.
    within_budget = within_shell_budget(polydata.GetNumberOfCells())
    if count < 2:
        within = _within_shell_intersections(polydata, within_budget)
        if within is None:
            return Finding(
                'self_intersections', 0, Severity.WARNING,
                within_budget.not_evaluated_reason('within-shell triangles'),
                evaluated=False,
                details={'within_shell_evaluated': False,
                         'shells': count,
                         'workload': within_budget.workload,
                         'limited_by': within_budget.limited_by},
                engine_impact={'snappy': 'Intersecting skins can make region selection ambiguous.'})
        crossings, where, tested = within
        return Finding(
            'self_intersections', crossings,
            Severity.ERROR if crossings else Severity.OK,
            f'{count_text(crossings, "self-intersecting triangle pair")} '
            f'across {tested:,} triangles of a single shell.',
            tuple(where), repairable_by=('tess.detect_intersections',),
            evaluated=True,
            details={'within_shell_evaluated': True,
                     'within_shell': crossings,
                     'triangles_tested': tested,
                     'shells': count, 'pairs_tested': 0},
            engine_impact={'snappy': 'Intersecting skins can make region selection ambiguous.'})
    # DP-1159. One shell at a time, and only the pairs whose boxes meet.
    # This used to keep a `SpecifiedRegions` copy of every shell, and each
    # copy carried every point of the whole surface, so memory was shells x
    # points x 24 bytes; it then wrote out every shell pair as a Python list
    # before the first budget check. MEASURED: a 1 MB triangle-soup OBJ
    # peaked at 10.3 GB and 8,000 separate cubes at 9.2 GB, and either could
    # die in DeepCopy or raise MemoryError on the import thread.
    shells = _ShellIndex(connectivity, count)
    if budget is None:
        from .budget import budget_from_settings

        budget = budget_from_settings('self_intersections')
    budget.check = budget.check or 'self_intersections'
    sizes = shells.sizes
    total_pairs = count * (count - 1) // 2

    within = 0, [], 0
    for region in range(count):
        if budget.cancelled:
            return _cancelled_before_pairs(count, total_pairs, region)
        try:
            within_budget.check_in(
                progress=f'{region:,} of {count:,} shells')
        except (BudgetExceeded, Cancelled):
            within = None
            break
        if sizes[region] < 2:
            # Nothing to cross; this is what the scan would say without
            # building the shell at all.
            within = within[0], within[1], within[2] + int(sizes[region])
            continue
        one = _within_shell_intersections(shells.shell(region), within_budget)
        if one is None:
            within = None
            break
        within = (within[0] + one[0],
                  within[1] + one[1][:max(0, 50 - len(within[1]))],
                  within[2] + one[2])
    shells.forget()

    # Two shells whose boxes do not meet cannot cross, so those pairs are
    # decided without running the intersection. The sweep runs along the axis
    # that leaves the fewest boxes overlapping, and the pairs are counted
    # first and generated lazily second, so nothing here is O(shells^2) in
    # memory.
    sweep = shells.sweep()
    candidate_pairs, candidate_units = sweep.count(budget)
    budget.workload = candidate_units
    by_bounds = total_pairs - candidate_pairs
    budget.report(
        f'checking {count_text(candidate_pairs, "shell pair")} whose bounds '
        f'meet, of {count_text(total_pairs, "shell pair")} across '
        f'{cells:,} triangles', 0.0)

    intersections = 0
    found_at: dict[tuple[int, int], list] = {}
    done_units = 0.0
    tested = 0
    touching = 0

    def sampled_locations():
        points = []
        for key in sorted(found_at):
            points.extend(found_at[key][:max(0, 50 - len(points))])
            if len(points) >= 50:
                break
        return points

    def partial_finding(said, extra):
        """DP-435. What the within-shell half found is knowledge too.

        The pairwise half is the expensive one -- 325 shell pairs over
        399,966 triangles is 5.05e10 work units, which is quoted at eleven
        hours -- and when it gave up it discarded the within-shell result
        along with its own, so a surface whose triangles had already been
        measured as crossing each other was reported as though nothing had
        been looked at. Each half now says for itself whether it ran.
        """
        crossed = 0 if within is None else within[0]
        points = sampled_locations()
        if within is not None:
            points.extend(within[1][:max(0, 50 - len(points))])
        if crossed:
            said = (f'{said} '
                    f'{count_text(crossed, "self-intersecting triangle pair")} '
                    f'within a shell, found before that.')
        details = dict(extra)
        details.update({'within_shell_evaluated': within is not None,
                        'within_shell': crossed,
                        'triangles_tested': 0 if within is None else within[2],
                        'shells': count,
                        'pairs_by_bounds': by_bounds,
                        'pairs_intersected': tested})
        return Finding(
            'self_intersections', intersections + crossed,
            Severity.ERROR if crossed else Severity.INFO,
            said, tuple(points[:50]),
            repairable_by=('tess.detect_intersections',) if crossed else (),
            evaluated=False, details=details,
            engine_impact={'snappy': 'Intersecting skins can make region selection ambiguous.'})

    pending = sweep.pairs(budget)
    while True:
        progress = f'{tested} of {candidate_pairs} shell pairs'
        try:
            # The next pair first: when every pair was decided by its bounds
            # there is nothing left to spend an allowance on, and checking in
            # before finding that out reported a finished check as unrun.
            pair = next(pending, None)
            if pair is None:
                break
            budget.check_in(progress=progress)
        except BudgetExceeded as error:
            # Partial knowledge is still knowledge: report what was found and
            # say plainly that the rest was not looked at, and why.
            return partial_finding(
                budget.not_evaluated_reason(progress),
                {'partial': True, 'pairs_tested': by_bounds + tested,
                 'pairs_total': total_pairs, 'workload': budget.workload,
                 'limited_by': budget.limited_by, 'reason': str(error)})
        except Cancelled:
            return partial_finding(
                f'Not evaluated: cancelled after {progress}.',
                {'cancelled': True, 'pairs_tested': by_bounds + tested,
                 'pairs_total': total_pairs})
        left, right = pair
        outcome = _intersect_pair(shells.shell(left), shells.shell(right),
                                  budget)
        if outcome is None:
            return partial_finding(
                budget.not_evaluated_reason(progress),
                {'partial': True, 'pairs_tested': by_bounds + tested,
                 'pairs_total': total_pairs, 'workload': budget.workload,
                 'limited_by': budget.limited_by,
                 'reason': 'a single shell pair exceeded the budget'})
        found, sampled = outcome
        if found and _only_touch(shells.shell(left), shells.shell(right),
                                 budget):
            found, sampled = 0, []
            touching += 1
        tested += 1
        intersections += found
        if found or sampled:
            found_at[pair] = [tuple(point) for point in sampled[:50]]
        done_units += float(sizes[left]) * float(sizes[right])
        budget.observe(done_units)
        budget.report(f'{tested} of {candidate_pairs} shell pairs',
                      tested / max(candidate_pairs, 1))
    shells.forget()
    locations = sampled_locations()

    crossings = 0 if within is None else within[0]
    if within is not None:
        locations.extend(
            point for point in within[1][:max(0, 50 - len(locations))])
    total = intersections + crossings
    said = (f'{count_text(intersections, "pairwise shell intersection curve")}'
            f'; {count_text(crossings, "self-intersecting triangle pair")} '
            f'within a shell.')
    if touching:
        said += (f' {count_text(touching, "shell pair")} '
                 f'{agreeing(touching, "touches", "touch")} without crossing.')
    if within is None:
        curves = count_text(intersections, 'pairwise shell intersection curve')
        why = within_budget.not_evaluated_reason('within-shell triangles')
        said = f'{curves}; {why}'
    return Finding(
        'self_intersections', total,
        Severity.ERROR if total else (
            Severity.WARNING if within is None else Severity.OK),
        said,
        # Plan 26 WP7.2. This was `()`, so `repair_plan.suggest` could not emit
        # the action on either route: the tessellated branch filters on
        # `repairable_by`, and the CAD branch's always-include list holds only
        # `cad.*` ids. The action was registered and runnable through the
        # facade and no control ever offered it. Naming it here is the whole
        # fix -- `tess.detect_intersections` reports and changes nothing
        # (band 0), so suggesting it is never destructive.
        tuple(locations[:50]), repairable_by=('tess.detect_intersections',),
        evaluated=within is not None,
        details={'pairs_tested': total_pairs, 'workload': budget.workload,
                 'shells': count, 'pairs_by_bounds': by_bounds,
                 'pairs_intersected': tested,
                 'pairs_touching': touching,
                 'within_shell_evaluated': within is not None,
                 'within_shell': crossings,
                 'triangles_tested': 0 if within is None else within[2]},
        engine_impact={'snappy': 'Intersecting skins can make region selection ambiguous.'})


def bodies_that_share_edges(polydata, closure) -> dict:
    """``{name: triangle ids}`` of the closed bodies of one surface file that
    share whole edges, or ``{}`` when they cannot be told apart for sure.

    DP-8448. MEASURED on a bed at the end of its hall and on two equal boxes
    side by side, one STL each: "The surface does not bound a volume: 5 edges
    with more than two" and "2 duplicate triangles", with repairs that would
    have taken the wall out of one of the two. *closure* is the finding of
    :func:`surface_not_closed`; an edge with one triangle is a real hole.
    """
    from vtkmodules.util.numpy_support import vtk_to_numpy

    from ..domain_topology import _classifier

    details = closure.details or {}
    corners = _triangle_corners(polydata)
    if (corners is None or details.get('edges_with_one_triangle')
            or not details.get('edges_with_more_than_two')):
        return {}
    faces = vtk_to_numpy(
        polydata.GetPolys().GetConnectivityArray()).reshape(-1, 3)
    return {f'body {at}': run for at, run in enumerate(
        _classifier().closed_runs(faces.tolist()), 1)}


#: DP-8448. What to do where bodies that touch cannot be told apart.
TOUCHING_BODIES_ADVICE = (
    'If these are closed bodies that touch, import them as STEP, or each '
    'body from a file of its own.')


def with_bodies_told_apart(findings, polydata) -> list:
    """*findings* on a surface file, its bodies that share edges read one by
    one (DP-8448); an error that stays says what to do about it."""
    closure = next((item for item in findings
                    if item.kind == 'surface_not_closed'), None)
    details = getattr(closure, 'details', None) or {}
    if (details.get('edges_with_one_triangle')
            or not details.get('edges_with_more_than_two')):
        return list(findings)
    bodies = bodies_that_share_edges(polydata, closure)
    if bodies:
        apart = _bodies_apart(polydata, bodies)
        crossed = self_intersections(apart)
        if not crossed.count:
            again = {'self_intersections': crossed,
                     'inconsistent_orientation': orientation(apart),
                     'fluid_seed': fluid_seed(apart)}
            return [again.get(item.kind, item) for item in findings] + [
                region_shells(polydata, bodies)]
    return [replace(item, message=f'{item.message} {TOUCHING_BODIES_ADVICE}')
            if item is closure else item for item in findings]


def self_intersections_of_bodies(findings, polydata, region_cells) -> list:
    """*findings* with the self-intersections counted body by body.

    DP-8308. Two bodies of one import that meet in a corner share its point,
    so the shells were read as one, and the walls that lie on each other as a
    shell folded onto itself. *region_cells* says which triangles are whose.
    """
    crossed = any(item.kind == 'self_intersections' and item.count
                  for item in findings)
    apart = (_bodies_apart(polydata, region_cells)
             if crossed and len(region_cells) > 1 else None)
    if apart is None:
        return list(findings)
    return [self_intersections(apart) if item.kind == 'self_intersections'
            else item for item in findings]


def _bodies_apart(polydata, region_cells):
    """*polydata* with no point in common between two bodies, or ``None``
    when *region_cells* does not hold every triangle."""
    import numpy as np
    from vtkmodules.util.numpy_support import (
        numpy_to_vtk, numpy_to_vtkIdTypeArray)
    from vtkmodules.vtkCommonCore import vtkPoints
    from vtkmodules.vtkCommonDataModel import vtkCellArray

    parts = [np.asarray(list(cells), dtype=np.int64)
             for cells in region_cells.values()]
    corners = _triangle_corners(polydata)
    if (corners is None or
            sum(part.size for part in parts) != polydata.GetNumberOfCells()):
        return None
    points, triangles, base = [], [], 0
    for part in parts:
        used, ids = np.unique(corners[part].reshape(-1, 3), axis=0,
                              return_inverse=True)
        points.append(used)
        triangles.append(ids.reshape(-1) + base)
        base += len(used)
    apart, holder, cells = vtkPolyData(), vtkPoints(), vtkCellArray()
    holder.SetData(numpy_to_vtk(np.concatenate(points), deep=True))
    ids = np.concatenate(triangles).astype(np.int64)
    cells.SetData(
        numpy_to_vtkIdTypeArray(np.arange(0, ids.size + 1, 3, dtype=np.int64),
                                deep=True),
        numpy_to_vtkIdTypeArray(ids, deep=True))
    apart.SetPoints(holder)
    apart.SetPolys(cells)
    return apart


def _intersect_pair(left, right, budget):
    """One shell-pair intersection, abandonable.

    ``vtkIntersectionPolyDataFilter`` is a single opaque call that never
    yields, so polling around it is not enough -- the propeller spent seven
    hours inside one.

    MEASURED: abandoning it on a *thread* segfaults the process. The thread
    cannot be killed, so it stays inside VTK mutating objects the caller then
    keeps using. Running it in a child process instead means an overrun can be
    killed outright, which is the whole point of having a budget.

    Returns ``None`` when the pair was abandoned, and a
    ``(cell_count, points)`` pair otherwise.
    """
    import json
    import subprocess
    import sys
    import tempfile
    from pathlib import Path

    from vtkmodules.vtkFiltersGeneral import vtkIntersectionPolyDataFilter
    from .budget import BudgetPolicy

    def in_process():
        test = vtkIntersectionPolyDataFilter()
        test.SetInputData(0, left)
        test.SetInputData(1, right)
        test.Update()
        curves = test.GetOutput()
        total = curves.GetNumberOfPoints()
        return (int(curves.GetNumberOfCells()),
                [list(curves.GetPoint(index)) for index in range(min(total, 50))])

    if budget is None or budget.policy is BudgetPolicy.NEVER_LIMIT:
        return in_process()

    remaining = budget.abort_seconds - budget.elapsed
    if remaining <= 0:
        return None

    from vtkmodules.vtkIOXML import vtkXMLPolyDataWriter

    from foammesh.support import temp_folders

    with tempfile.TemporaryDirectory(
            prefix='intersect-', dir=temp_folders.session_folder()) as scratch:
        root = Path(scratch)
        for name, data in (('left.vtp', left), ('right.vtp', right)):
            writer = vtkXMLPolyDataWriter()
            writer.SetFileName(str(root / name))
            writer.SetInputData(data)
            writer.Write()
        result_path = root / 'result.json'
        import time as _time

        # MEASURED: the child is a fresh interpreter, and without this it
        # cannot import foammesh at all -- the parent's runtime sys.path is not
        # inherited. Every launch failed instantly, the fallback below ran the
        # unbounded call instead, and the budget did nothing whatsoever.
        import os

        package_root = Path(__file__).resolve().parents[4]
        environment = dict(os.environ)
        existing = environment.get('PYTHONPATH', '')
        environment['PYTHONPATH'] = (
            f'{package_root}{os.pathsep}{existing}' if existing
            else str(package_root))

        child_started = _time.monotonic()
        try:
            subprocess.run(
                intersect_worker_command(root / 'left.vtp',
                                         root / 'right.vtp', result_path),
                timeout=max(remaining, 1.0), check=True,
                capture_output=True, env=environment,
                stdin=subprocess.DEVNULL,
                # Plan 45: no console window from a console-less build.
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        except subprocess.TimeoutExpired:
            budget.add_external_seconds(_time.monotonic() - child_started)
            budget.report(
                'abandoning a shell pair that exceeded its allowance; the '
                'geometry may have coincident or interpenetrating shells')
            return None
        except (subprocess.SubprocessError, OSError) as error:
            # Never fall back to the unbounded in-process call: that is what
            # silently reinstated a hang the budget was written to prevent.
            # A check that cannot be run safely is reported as not run.
            budget.add_external_seconds(_time.monotonic() - child_started)
            budget.report(
                f'could not run the bounded intersection check: {error}')
            return None
        budget.add_external_seconds(_time.monotonic() - child_started)
        if not result_path.is_file():
            return None
        document = json.loads(result_path.read_text(encoding='utf-8'))
        return int(document.get('cells', 0)), document.get('points') or []


def intersect_worker_command(left, right, result) -> list[str]:
    """How this build starts the shell-intersection child.

    DP-6654: the packaged FoamMesh.exe has no `-m`. Given one it started a
    second window, which wrote no result (so the check was never run) and
    left a session the next start reported as a crash.
    """
    import sys

    paths = [str(left), str(right), str(result)]
    if getattr(sys, 'frozen', False):
        return [sys.executable, '--intersect-worker', *paths]
    return [sys.executable, '-m',
            'foammesh.core.geometry.diagnostics._intersect_worker', *paths]


def small_features_vs_target(polydata, target_cell_size: float | None) -> Finding:
    if target_cell_size is None:
        return Finding(
            'small_features_vs_target', 0, Severity.INFO,
            'Small-feature impact not evaluated: target cell size is not configured.',
            evaluated=False,
            engine_impact={'snappy': 'Features below attainable cell size may not snap.'})
    threshold = 2 * float(target_cell_size)
    locations, count, minimum = [], 0, None
    for cell_id in range(polydata.GetNumberOfCells()):
        cell = polydata.GetCell(cell_id)
        ids = [cell.GetPointId(i) for i in range(cell.GetNumberOfPoints())]
        for left, right in zip(ids, ids[1:] + ids[:1]):
            length = _distance(polydata.GetPoint(left), polydata.GetPoint(right))
            minimum = length if minimum is None else min(minimum, length)
            if length < threshold:
                count += 1
                if len(locations) < 50:
                    a, b = polydata.GetPoint(left), polydata.GetPoint(right)
                    locations.append(tuple((a[i] + b[i]) / 2 for i in range(3)))
    return Finding(
        'small_features_vs_target', count,
        Severity.INFO if count else Severity.OK,
        f'{count_text(count, "surface edge")} '
        f'{agreeing(count, "is", "are")} smaller than twice target '
        'cell size.',
        tuple(locations), characteristic_size=minimum,
        characteristic_unit='m',
        engine_impact={'snappy': 'Sub-cell features may require higher refinement.'},
        details={'target_cell_size': float(target_cell_size), 'threshold': threshold})


def is_watertight(polydata) -> bool:
    return bool(polydata.GetNumberOfCells() and vtkSelectEnclosedPoints.IsSurfaceClosed(polydata))


def check_all(polydata, *, target_cell_size: float | None = None,
              budget=None, source_file=None) -> list[Finding]:
    """Run every readiness check.

    ``budget`` carries the cancellation flag and progress channel shared by the
    whole import, so one Cancel press stops the run wherever it has reached.

    ``source_file`` is the artifact the surface was read from, when the caller
    has one. Only ``dropped_facets`` uses it, and only it can: every other
    check here is a property of the polydata and cannot see what the read
    already removed.
    """
    # DP-408. The closure census is taken here anyway, and `fluid_seed` needs
    # it to say which way the surface failed to close. Handing the finding on
    # costs nothing, spares a second walk of every edge on every import, and
    # means the two sentences cannot disagree about the same surface.
    findings: list = []
    closure = None

    def said(part, words):
        # DP-9089: a large surface stayed under one unmoving bar for minutes
        if budget is not None:
            budget.report(f'Checking the surface: {words}', part / 8)

    said(0, 'open edges')
    closure = surface_not_closed(polydata)
    findings += [open_edges(polydata), closure]
    said(1, 'edges and points')
    findings += [non_manifold_edges(polydata), duplicate_points(polydata)]
    said(2, 'facets')
    findings += [dropped_facets(polydata, source_file)]
    said(3, 'triangle quality')
    findings += [*triangle_quality(polydata)]
    said(4, 'face directions')
    findings += [orientation(polydata)]
    said(5, 'separate parts')
    findings += [shells_and_fragments(polydata)]
    said(6, 'crossing triangles')
    findings += [self_intersections(polydata, budget=budget),
                 unit_sanity(polydata)]
    said(7, 'inside and small features')
    findings += [fluid_seed(polydata, closure),
                 small_features_vs_target(polydata, target_cell_size),
                 planar_section(polydata)]
    return findings


def _distance(a, b):
    return math.sqrt(sum((a[i] - b[i]) ** 2 for i in range(3)))


def _triangle_area(a, b, c):
    return .5 * math.sqrt(sum(value * value for value in _cross(
        tuple(b[i] - a[i] for i in range(3)), tuple(c[i] - a[i] for i in range(3)))))


def _centroid(a, b, c):
    return tuple(float((a[i] + b[i] + c[i]) / 3) for i in range(3))


def _cross(a, b):
    return (a[1] * b[2] - a[2] * b[1],
            a[2] * b[0] - a[0] * b[2],
            a[0] * b[1] - a[1] * b[0])


def _dot(a, b):
    return sum(a[i] * b[i] for i in range(3))
