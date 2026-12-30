"""Experimental, bounded uniform-grid surface wrapper (VTK backend)."""
from __future__ import annotations

import math
from dataclasses import dataclass

from .diagnostics import assess
from .diagnostics import is_watertight


MAX_RESOLUTION = 256
MAX_MEMORY_BYTES = 768 * 1024 * 1024


class WrapError(ValueError):
    def __init__(self, code: str, message: str, *, details=None):
        super().__init__(f'{code}: {message}')
        self.code = code
        self.message = message
        self.details = details or {}


@dataclass(frozen=True)
class WrapEstimate:
    resolution: int
    dimensions: tuple[int, int, int]
    memory_bytes: int
    voxel_size: float
    expected_min_feature: float

    def to_dict(self):
        return self.__dict__.copy()


def estimate(polydata, *, resolution: int = 64,
             smallest_feature: float | None = None) -> WrapEstimate:
    if smallest_feature is not None:
        if float(smallest_feature) <= 0:
            raise ValueError('smallest_feature must be positive')
        bounds = polydata.GetBounds()
        longest = max(bounds[i * 2 + 1] - bounds[i * 2] for i in range(3))
        target_h = float(smallest_feature) / 2
        requested = max(16, round(longest / target_h) + 1)
        if requested > MAX_RESOLUTION:
            raise WrapError(
                'resolution_over_budget',
                f'smallest_feature requires resolution {requested}, '
                f'above the {MAX_RESOLUTION} cap',
                details={
                    'requested_resolution': requested,
                    'maximum_resolution': MAX_RESOLUTION,
                    'minimum_smallest_feature':
                        2 * longest / (MAX_RESOLUTION - 1),
                })
        resolution = int(requested)
    resolution = int(resolution)
    if resolution < 16 or resolution > MAX_RESOLUTION:
        raise WrapError('resolution_over_budget',
                        f'resolution must be 16..{MAX_RESOLUTION}')
    bounds = polydata.GetBounds()
    lengths = tuple(bounds[i * 2 + 1] - bounds[i * 2] for i in range(3))
    diagonal = math.sqrt(sum(value * value for value in lengths))
    if diagonal <= 0:
        raise ValueError('geometry has no finite wrapping extent')
    longest = max(lengths)
    dimensions = tuple(max(16, round(resolution * length / longest))
                       for length in lengths)
    memory = math.prod(dimensions) * 24
    if memory > MAX_MEMORY_BYTES:
        raise WrapError('resolution_over_budget',
                        'estimated memory exceeds hard cap',
                        details={'memory_bytes': memory, 'cap_bytes': MAX_MEMORY_BYTES})
    voxel = longest / max(1, resolution - 1)
    return WrapEstimate(resolution, dimensions, memory, voxel, 2 * voxel)


def wrap(polydata, *, resolution: int = 64, smallest_feature: float | None = None,
         max_gap: float | None = None,
         smoothing_strength: float = 1.0, max_deviation: float | None = None,
         minimum_component_size: int = 27, decimation: float = 0.0,
         regions_to_retain=None, mode: str = 'external', fluid_seeds=None,
         cancelled=None, reached=None):
    from vtkmodules.all import (
        vtkFlyingEdges3D, vtkImageDilateErode3D, vtkImageThresholdConnectivity,
        vtkPoints, vtkQuadricDecimation,
        vtkTriangleFilter, vtkWindowedSincPolyDataFilter)

    from .occupancy import sampled_distance, wall_occupancy
    from .wrap_leak import sentence, went_inside, with_finding

    def checkpoint(stage):
        # DP-7065. *reached* hears each stage as it is passed: the wrap
        # child (``wrap_process``) tells its parent how far it got.
        if reached is not None:
            reached(stage)
        if cancelled is not None and cancelled():
            raise WrapError('operation_cancelled',
                            f'wrap cancelled after {stage}',
                            details={'stage': stage})

    checkpoint('start')
    # ``smallest_feature`` (Appendix A §5.2) drives the grid: h = feature / 2,
    # so the resolution follows from the longest extent. It overrides the raw
    # resolution knob when supplied.
    sizing = estimate(
        polydata, resolution=resolution, smallest_feature=smallest_feature)
    # Appendix A §5.2: default max gap to close is 4h.
    gap = float(max_gap) if max_gap is not None else sizing.voxel_size * 4
    if gap <= 0 or not math.isfinite(gap):
        raise ValueError('maximum gap must be positive and finite')
    # Appendix A §5.2: default source-to-wrap deviation budget is 1.5h. This
    # bounds smoothing distortion; the hard rejection gate stays opt-in so the
    # deliberate gap-bridging skin (which legitimately sits far from the source)
    # is reported rather than rejected.
    smoothing_budget = (float(max_deviation) if max_deviation is not None
                        else 1.5 * sizing.voxel_size)
    bounds = list(polydata.GetBounds())
    # Preserve the requested spacing after padding.  Keeping the unpadded
    # dimensions here made h grow with the padding and caused a nominal 3h
    # aperture to disappear before morphology even ran.
    padding = max(4 * sizing.voxel_size, gap + sizing.voxel_size)
    # Centre each axis on a grid node.  Besides making repeated runs stable,
    # this avoids the half-voxel phase shift that can quantise a 3h aperture
    # directly from two open voxels to four as padding changes.
    aligned_axes = []
    dimensions = []
    for axis in range(3):
        lower, upper = bounds[2 * axis:2 * axis + 2]
        centre = (lower + upper) / 2
        half_cells = max(8, int(math.ceil(
            ((upper - lower) / 2 + padding) / sizing.voxel_size)))
        aligned_axes.extend((centre - half_cells * sizing.voxel_size,
                             centre + half_cells * sizing.voxel_size))
        dimensions.append(2 * half_cells + 1)
    model_bounds = tuple(aligned_axes)
    dimensions = tuple(dimensions)
    memory_bytes = math.prod(dimensions) * 24
    if memory_bytes > MAX_MEMORY_BYTES:
        raise WrapError('resolution_over_budget',
                        'estimated padded-grid memory exceeds hard cap',
                        details={'memory_bytes': memory_bytes,
                                 'cap_bytes': MAX_MEMORY_BYTES})
    grid_metrics = {**sizing.to_dict(), 'dimensions': dimensions,
                    'memory_bytes': memory_bytes, 'padding': padding}
    stages = [{'stage': 'grid_sizing', 'status': 'done',
               'metrics': grid_metrics}]
    if mode not in {'external', 'internal'}:
        raise ValueError('wrap mode must be external or internal')
    if mode == 'internal':
        if not fluid_seeds:
            raise WrapError('leak_detected', 'internal wrapping requires a fluid seed',
                            details={'breach_locations': []})
        oversized = [
            opening for opening in _boundary_openings(polydata)
            if opening['span'] > gap + sizing.voxel_size * 1e-6]
        if oversized:
            markers = [point for opening in oversized
                       for point in opening['locations']][:50]
            raise WrapError(
                'leak_detected',
                'source opening exceeds the configured maximum gap',
                details={'breach_locations': markers,
                         'opening_span': max(item['span'] for item in oversized),
                         'max_gap': gap})
    # Plan 36 RP5: the distance-occupancy block is shared with the fluid-space
    # field, which samples the same distance only near the surface.
    sampled = sampled_distance(polydata, model_bounds, dimensions)
    checkpoint('distance_field')
    occupancy = wall_occupancy(polydata, model_bounds, dimensions,
                               .75 * sizing.voxel_size, sampled=sampled)
    checkpoint('occupancy')
    stages.extend([
        {'stage': 'distance_field', 'status': 'done',
         'metrics': {'dimensions': dimensions}},
        {'stage': 'occupancy', 'status': 'done',
         'metrics': {'iso_distance': .75 * sizing.voxel_size}},
    ])
    radius = max(0, int(math.ceil(
        gap / (2 * sizing.voxel_size))))
    kernel = 2 * radius + 1
    dilated = _dilated(occupancy, radius)
    checkpoint('morphological_closing')
    stages.append({'stage': 'morphological_closing', 'status': 'done',
                   'metrics': {'maximum_gap': gap,
                               'radius_voxels': radius,
                               'kernel': kernel}})
    seeds = vtkPoints()
    if mode == 'external':
        for x in (model_bounds[0], model_bounds[1]):
            for y in (model_bounds[2], model_bounds[3]):
                for z in (model_bounds[4], model_bounds[5]):
                    seeds.InsertNextPoint(x, y, z)
    else:
        for seed in fluid_seeds:
            seeds.InsertNextPoint(*map(float, seed))
    # DP-7120. The fluid is found on the dilated walls, before they are
    # eroded back. Eroding first (a closing, then the flood) undid the bridge
    # the dilation had just built over a gap in a thin sheet: at the middle
    # of the gap the bridge survives the erosion only if the walls' thickness
    # pays for it, which a surface has none of. MEASURED on slit_box.stl (a
    # 0.1 m slit along a 1 m box top, grid 64, maximum gap 0.25 m): the
    # slit reopened, the fluid ran into the box, and the "wrap" was a
    # double-walled skin round the walls with no inside to seed. Flooding
    # first decides what is connected while the gap is closed; growing the
    # fluid back by the same kernel then gives the closing's surface
    # everywhere the two agree, which is everywhere except such a bridge.
    classify = vtkImageThresholdConnectivity()
    classify.SetInputData(dilated)
    classify.SetSeedPoints(seeds)
    classify.ThresholdBetween(0, 0)
    classify.SetInValue(1)
    classify.SetOutValue(0)
    classify.ReplaceInOn()
    classify.ReplaceOutOn()
    classify.Update()
    checkpoint('seeded_classification')
    left_open = (_left_open(polydata, classify.GetOutput(), gap)
                 if mode == 'external' else None)
    leak = (went_inside(polydata, sampled, classify.GetOutput(), gap)
            if mode == 'external' else None)
    checkpoint('leak_check')
    breach_locations = _classification_breaches(
        classify.GetOutput()) if mode == 'internal' else []
    if breach_locations:
        # Padding contact proves the leak; source boundary samples provide the
        # actionable viewport hints at the actual opening instead of markers
        # on the artificial grid boundary.
        breach_locations = _boundary_samples(polydata) or breach_locations
        raise WrapError('leak_detected', 'internal fluid region reaches wrap padding',
                        details={'breach_locations': breach_locations})
    regrown = _dilated(classify.GetOutput(), radius)
    checkpoint('fluid_regrowth')
    contour = vtkFlyingEdges3D()
    contour.SetInputData(regrown)
    contour.SetValue(0, .5)
    contour.Update()
    triangles = vtkTriangleFilter()
    triangles.SetInputConnection(contour.GetOutputPort())
    triangles.Update()
    output = triangles.GetOutput()
    if output.GetNumberOfCells() == 0:
        raise WrapError('leak_detected', 'wrapper produced no closed skin',
                        details={'breach_locations': []})
    extracted_cells = int(output.GetNumberOfCells())
    output, specks = _bodies(output, int(minimum_component_size or 0))
    checkpoint('surface_extraction')
    if minimum_component_size and output.GetNumberOfCells() < int(minimum_component_size):
        raise WrapError('leak_detected',
                        'retained wrapped component is below minimum size',
                        details={'cells': int(output.GetNumberOfCells()),
                                 'minimum_component_size': int(minimum_component_size)})
    stages.extend([
        {'stage': 'seeded_classification', 'status': 'done',
         'metrics': {'regions_requested': list(regions_to_retain or ()),
                     'retention': 'every_body', 'mode': mode,
                     'seed_count': seeds.GetNumberOfPoints()}},
        {'stage': 'despeckle', 'status': 'done',
         'metrics': {'cells_dropped': extracted_cells - int(output.GetNumberOfCells())}},
        {'stage': 'surface_extraction', 'status': 'done',
         'metrics': {'cells': int(output.GetNumberOfCells())}},
    ])
    # Appendix A §5.2: default smoothing is 20 windowed-sinc iterations, with a
    # bounded retry ladder (20 → 10 → 0) that backs off if smoothing pushes the
    # skin past the deviation budget.
    smooth_iterations = max(0, min(40, round(20 * smoothing_strength)))
    smoothing_attempts = []
    unsmoothed = output
    for iterations in dict.fromkeys((smooth_iterations, min(10, smooth_iterations), 0)):
        candidate = unsmoothed
        if iterations:
            smooth = vtkWindowedSincPolyDataFilter()
            smooth.SetInputData(unsmoothed)
            smooth.SetNumberOfIterations(iterations)
            smooth.SetPassBand(.1)
            smooth.BoundarySmoothingOff()
            smooth.FeatureEdgeSmoothingOff()
            smooth.NormalizeCoordinatesOn()
            smooth.Update()
            candidate = smooth.GetOutput()
        measured = _deviation(polydata, candidate)
        smoothing_attempts.append({'iterations': iterations, 'deviation': measured['max']})
        if measured['max'] <= smoothing_budget:
            output = candidate
            break
        output = candidate
        checkpoint('smoothing_attempt')
    output, moved_back = _on_the_surface(
        polydata, output, sizing.voxel_size)
    stages.append({'stage': 'deviation_bounded_smoothing', 'status': 'done',
                   'metrics': {'strength': smoothing_strength,
                               'attempts': smoothing_attempts,
                               'points_moved_back': moved_back}})
    checkpoint('deviation_bounded_smoothing')
    if decimation > 0:
        reducer = vtkQuadricDecimation()
        reducer.SetInputData(output)
        reducer.SetTargetReduction(min(.9, max(0.0, float(decimation))))
        reducer.VolumePreservationOn()
        reducer.Update()
        candidate = reducer.GetOutput()
        candidate_deviation = _deviation(polydata, candidate)
        if candidate_deviation['max'] <= smoothing_budget:
            output = candidate
    stages.append({'stage': 'decimation', 'status': 'done',
                   'metrics': {'target_reduction': decimation,
                               'cells': int(output.GetNumberOfCells())}})
    checkpoint('decimation')
    output = _wound_outward(output)
    repaint = _repaint_patches(polydata, output, 2 * sizing.voxel_size)
    checkpoint('patch_repaint')
    stages.append({'stage': 'patch_repaint', 'status': 'done', 'metrics': repaint})
    if not is_watertight(output):
        breaches = _boundary_samples(output)
        raise WrapError('leak_detected', 'wrapped skin is not watertight',
                        details={'breach_locations': breaches})
    deviation = _deviation(polydata, output)
    new_skin_fraction = _new_skin_fraction(polydata, output, 2 * sizing.voxel_size)
    if max_deviation is not None and deviation['max'] > float(max_deviation):
        raise WrapError('deviation_exceeded', 'wrap exceeds the deviation budget',
                        details={'measured': deviation['max'],
                                 'permitted': float(max_deviation)})
    stages.append({'stage': 'deviation_measurement', 'status': 'done',
                   'metrics': deviation})
    diagnostics = with_finding(assess(output), leak, output).to_dict()
    volume = _volumes(polydata, output)
    grown = (None if leak or left_open or volume is None
             else _volume_change(volume))
    stages.append({'stage': 'rediagnosis', 'status': 'done',
                   'metrics': {'readiness': diagnostics['readiness']}})
    report = {
        'experimental': True, 'backend': 'vtk_uniform_implicit',
        'estimate': grid_metrics, 'max_gap': gap,
        'smoothing_strength': smoothing_strength,
        'smoothing_iterations': smooth_iterations,
        'smoothing_deviation_budget': smoothing_budget,
        'minimum_component_size': int(minimum_component_size),
        'deviation': deviation,
        'new_skin_fraction': new_skin_fraction,
        'diagnostics_after': diagnostics, 'stages': stages,
        'patch_transfer': repaint,
        'open_opening': left_open, 'leak': leak, 'volume_change': grown,
        'volume': volume and {'before': volume['before'],
                              'after': volume['after']},
        'warnings': [
            *([_open_sentence(left_open)] if left_open
              else [sentence(leak)] if leak else []),
            *([_specks_sentence(specks, int(minimum_component_size))]
              if specks else []),
            *([_volume_sentence(grown)]
              if grown is not None and abs(grown) > VOLUME_CHANGE_SAID
              else [])],
        'limitations': [
            'Uniform resolution; memory grows with resolution cubed.',
            'No sharp-feature preservation; edges round at voxel resolution.',
        ],
    }
    return output, report


#: DP-9252. Past this radius the grid is dilated by a distance map, whose
#: time does not grow with the radius: VTK's kernel took 11 minutes of ten
#: cores for a maximum gap of 1.5 m on a 1 m box.
_KERNEL_RADIUS = 3


def _dilated(image, radius: int):
    """*image* with its 1 voxels grown by *radius* voxels over its 0 voxels:
    the ellipsoid of VTK's kernel, whose half axis is ``radius + 0.5``."""
    if radius <= _KERNEL_RADIUS:
        from vtkmodules.vtkImagingMorphological import vtkImageDilateErode3D
        dilate = vtkImageDilateErode3D()
        dilate.SetInputData(image)
        dilate.SetKernelSize(*(2 * radius + 1,) * 3)
        dilate.SetDilateValue(1)
        dilate.SetErodeValue(0)
        dilate.Update()
        return dilate.GetOutput()
    import numpy as np
    from scipy import ndimage
    from vtkmodules.util.numpy_support import numpy_to_vtk, vtk_to_numpy
    from vtkmodules.vtkCommonDataModel import vtkImageData

    scalars = vtk_to_numpy(image.GetPointData().GetScalars())
    values = scalars.reshape(image.GetDimensions()[::-1])
    ones = values == 1
    if ones.any():
        near = ndimage.distance_transform_edt(~ones) <= radius + .5
        values = np.where(near & (values == 0), 1, values)
    result = vtkImageData()
    result.CopyStructure(image)
    result.GetPointData().SetScalars(numpy_to_vtk(
        values.astype(scalars.dtype).ravel(), deep=True))
    return result


#: DP-9387. A wrap that changes the volume by more than this says so: the
#: deviation budget, a multiple of the voxel, can be a fifth of a thin body.
VOLUME_CHANGE_SAID = .15
THIN = .2


def _volumes(source, wrapped) -> dict | None:
    """The volume of a closed *source* before and after the wrap, with the
    area before it, or ``None`` where *source* holds no volume."""
    from vtkmodules.vtkFiltersCore import vtkMassProperties

    if not is_watertight(source):
        return None
    measured = []
    for surface in (source, wrapped):
        mass = vtkMassProperties()
        mass.SetInputData(surface)
        mass.Update()
        measured.append((float(mass.GetVolume()), float(mass.GetSurfaceArea())))
    (before, area), (after, _) = measured
    if before <= 0 or area <= 0:
        return None
    return {'before': before, 'after': after, 'area': area}


def _volume_change(volume: dict) -> float | None:
    """How much of its volume a thin body gains (negative: loses), or
    ``None`` for a compact one."""
    before = volume['before']
    # Thin: the mean thickness is small beside the size of a cube of the
    # same volume.
    if 2 * before / volume['area'] > THIN * before ** (1 / 3):
        return None
    return (volume['after'] - before) / before


#: DP-9580. How much of its distance a point keeps where it comes back to an
#: edge or a corner: several points come back to one place there, and points
#: that coincide would leave triangles without an area.
_KEPT_AT_AN_EDGE = .1


def _on_the_surface(source, skin, voxel: float):
    """``(*skin* with its points on *source*, how many moved)``.

    DP-9580. The skin is taken round the grid cells that the surface goes
    through, so it lies about three quarters of a cell outside: a cube of
    100 mm at resolution 64 grew by 9.8 % in volume. Each point goes to the
    nearest place of the surface it is the skin of. Skin with no surface
    within two cells closes a gap and stays, with a gradual change between.

    A sheet with skin on both sides keeps its thickness: the two sides would
    fall together.
    """
    import numpy as np
    from vtkmodules.util.numpy_support import numpy_to_vtk, vtk_to_numpy
    from vtkmodules.vtkCommonCore import mutable, vtkPoints
    from vtkmodules.vtkCommonDataModel import (
        vtkGenericCell, vtkPolyData, vtkStaticCellLocator)

    from .facets import facets_only

    surface = facets_only(source)
    count = skin.GetNumberOfPoints()
    if not count or not surface.GetNumberOfCells():
        return skin, 0
    locator = vtkStaticCellLocator()
    locator.SetDataSet(surface)
    locator.BuildLocator()
    points = vtk_to_numpy(skin.GetPoints().GetData()).astype(float)
    nearest, facet = np.empty((count, 3)), np.empty(count, np.int64)
    place, cell = [0.0, 0.0, 0.0], vtkGenericCell()
    cell_id, sub_id, squared = mutable(0), mutable(0), mutable(0.0)
    for index, point in enumerate(points):
        locator.FindClosestPoint(point, place, cell, cell_id, sub_id, squared)
        nearest[index], facet[index] = place, int(cell_id)
    used, of_point = np.unique(facet, return_inverse=True)
    normals = np.array([_cell_normal(surface.GetCell(int(each))) or (0, 0, 0)
                        for each in used])
    away = points - nearest
    distance = np.linalg.norm(away, axis=1)
    height = np.einsum('ij,ij->i', away, normals[of_point]) / np.maximum(
        distance, 1e-300)
    near = distance <= 2 * voxel
    sides = [np.bincount(of_point[near & side], minlength=len(used)) > 0
             for side in (height > .5, height < -.5)]
    sheet = (sides[0] & sides[1])[of_point]
    kept = np.where(np.abs(height) > .99, 0.0, _KEPT_AT_AN_EDGE)
    kept = np.maximum(kept, np.clip(distance / voxel - 2, 0, 1))
    kept[sheet | (distance == 0)] = 1.0
    moves = kept < 1
    if not moves.any():
        return skin, 0
    # Only what moves is written: the rest stays as it is to the last digit.
    points[moves] = (nearest + away * kept[:, None])[moves]
    placed = vtkPoints()
    placed.SetDataType(skin.GetPoints().GetDataType())
    placed.SetData(numpy_to_vtk(points.astype(
        vtk_to_numpy(skin.GetPoints().GetData()).dtype), deep=True))
    output = vtkPolyData()
    output.SetPoints(placed)
    output.SetPolys(skin.GetPolys())
    return output, int(moves.sum())


def _volume_sentence(change: float) -> str:
    return (f'The wrap changes the volume by {change:+.0%}: it does not keep '
            'the shape of thin parts. Use a finer base resolution, or keep '
            'the surface without a wrap.')


def _regions(output):
    """The connected region of each triangle of *output*, counted from 0."""
    from vtkmodules.util.numpy_support import vtk_to_numpy
    from vtkmodules.vtkFiltersCore import vtkPolyDataConnectivityFilter

    connectivity = vtkPolyDataConnectivityFilter()
    connectivity.SetInputData(output)
    connectivity.SetExtractionModeToAllRegions()
    connectivity.ColorRegionsOn()
    connectivity.Update()
    # The filter numbers the points anew and leaves the triangles in order.
    coloured = connectivity.GetOutput()
    of_point = vtk_to_numpy(coloured.GetPointData().GetArray('RegionId'))
    corners = vtk_to_numpy(coloured.GetPolys().GetConnectivityArray())
    return of_point[corners.reshape(-1, 3)[:, 0]].astype(int)


def _bodies(output, smallest: int):
    """``(the skin without its specks, how many specks went)``.

    DP-8861. Only the largest connected region was kept. That lost the second
    body of a file, and the obstacle inside an internal flow. Each region
    lies round something of the source, so only those of fewer than
    *smallest* triangles go; the largest one always stays.

    DP-8862. The points of what goes, go with it: the bounds of the skin
    counted them.
    """
    import numpy as np
    from vtkmodules.util.numpy_support import (
        numpy_to_vtk, numpy_to_vtkIdTypeArray, vtk_to_numpy)
    from vtkmodules.vtkCommonCore import vtkPoints
    from vtkmodules.vtkCommonDataModel import vtkCellArray, vtkPolyData

    region = _regions(output)
    sizes = np.bincount(region)
    stays = sizes >= smallest
    stays[sizes.argmax()] = True
    specks = int(np.count_nonzero((sizes > 0) & ~stays))
    if not specks:
        return output, 0
    corners = vtk_to_numpy(
        output.GetPolys().GetConnectivityArray()).reshape(-1, 3)[stays[region]]
    used, corners = np.unique(corners, return_inverse=True)
    points = vtkPoints()
    points.SetData(numpy_to_vtk(
        vtk_to_numpy(output.GetPoints().GetData())[used], deep=True))
    triangles = vtkCellArray()
    corners = np.asarray(corners).reshape(-1).astype(np.int64)
    triangles.SetData(
        numpy_to_vtkIdTypeArray(
            np.arange(0, corners.size + 1, 3, dtype=np.int64), deep=True),
        numpy_to_vtkIdTypeArray(corners, deep=True))
    kept = vtkPolyData()
    kept.SetPoints(points)
    kept.SetPolys(triangles)
    return kept, specks


def _specks_sentence(specks: int, smallest: int) -> str:
    return (f'{specks} separate '
            f'{"piece" if specks == 1 else "pieces"} of the wrapped surface '
            f'with fewer than {smallest} triangles '
            f'{"was" if specks == 1 else "were"} left out. Lower '
            'Minimum component cells, or wrap on a finer grid, to keep '
            f'{"it" if specks == 1 else "them"}.')


def _wound_outward(output):
    """The skin, wound so that its normals point out of what it encloses.

    DP-7120. The contour is taken round the fluid that the flood reached, and
    its triangles are wound towards the lower value. For an external wrap
    that value is the solid, so every wrap came back inside-out and the
    readiness check said so: MEASURED on a wrapped cube and on slit_box.stl,
    "the whole closed surface is wound inside-out". The winding is read off
    the enclosed volume rather than off the mode, so either mode is right.

    DP-8861. Each body by itself: the skin of an obstacle inside an internal
    flow is wound the other way round than the skin about that flow.
    """
    import numpy as np
    from vtkmodules.util.numpy_support import (
        numpy_to_vtkIdTypeArray, vtk_to_numpy)
    from vtkmodules.vtkCommonDataModel import vtkCellArray, vtkPolyData

    polys = output.GetPolys()
    if output.GetNumberOfCells() == 0 or polys is None:
        return output
    corners = vtk_to_numpy(polys.GetConnectivityArray())
    offsets = vtk_to_numpy(polys.GetOffsetsArray())
    if corners.size != 3 * (offsets.size - 1):
        return output
    points = vtk_to_numpy(output.GetPoints().GetData()).astype(float)
    corners = corners.reshape(-1, 3)
    triangles = points[corners]
    triangles = triangles - triangles.reshape(-1, 3).mean(axis=0)
    region = _regions(output)
    inward = np.bincount(region, weights=np.einsum(
        'ij,ij->i', triangles[:, 0],
        np.cross(triangles[:, 1], triangles[:, 2]))) < 0
    if not inward.any():
        return output
    turned = inward[region]
    corners = corners.copy()
    corners[turned] = corners[turned][:, ::-1]
    cells = vtkCellArray()
    cells.SetData(numpy_to_vtkIdTypeArray(offsets.astype(np.int64), deep=True),
                  numpy_to_vtkIdTypeArray(
                      corners.reshape(-1).astype(np.int64), deep=True))
    wound = vtkPolyData()
    wound.SetPoints(output.GetPoints())
    wound.SetPolys(cells)
    return wound


def _classification_breaches(image, limit: int = 50):
    """Return classified boundary voxels as physical coordinates (boundary slices only)."""
    from vtkmodules.util.numpy_support import vtk_to_numpy
    dims = image.GetDimensions()
    values = vtk_to_numpy(image.GetPointData().GetScalars()).reshape(
        (dims[2], dims[1], dims[0]))
    origin, spacing = image.GetOrigin(), image.GetSpacing()
    indices = set()
    import numpy as np
    for axis, coordinate in ((0, 0), (0, dims[2] - 1),
                             (1, 0), (1, dims[1] - 1),
                             (2, 0), (2, dims[0] - 1)):
        plane = np.take(values, coordinate, axis=axis)
        for pair in np.argwhere(plane > .5):
            if axis == 0:
                z, y, x = coordinate, int(pair[0]), int(pair[1])
            elif axis == 1:
                z, y, x = int(pair[0]), coordinate, int(pair[1])
            else:
                z, y, x = int(pair[0]), int(pair[1]), coordinate
            indices.add((x, y, z))
            if len(indices) >= limit:
                break
        if len(indices) >= limit:
            break
    return [[origin[i] + index[i] * spacing[i] for i in range(3)]
            for index in indices]


def _boundary_openings(polydata) -> list[dict]:
    """Measure connected source-boundary loops before voxel quantisation.

    The second-largest non-zero bounding-box extent is a conservative opening
    width for a planar loop and the narrow dimension for a long slit.
    """
    from vtkmodules.vtkCommonCore import vtkIdList
    from vtkmodules.vtkFiltersCore import vtkFeatureEdges

    edges = vtkFeatureEdges()
    edges.SetInputData(polydata)
    edges.BoundaryEdgesOn()
    edges.NonManifoldEdgesOff()
    edges.FeatureEdgesOff()
    edges.ManifoldEdgesOff()
    edges.Update()
    boundary = edges.GetOutput()
    adjacency = {}
    ids = vtkIdList()
    for cell_id in range(boundary.GetNumberOfCells()):
        boundary.GetCellPoints(cell_id, ids)
        cell_ids = [ids.GetId(index) for index in range(ids.GetNumberOfIds())]
        for left, right in zip(cell_ids, cell_ids[1:]):
            adjacency.setdefault(left, set()).add(right)
            adjacency.setdefault(right, set()).add(left)
    openings, remaining = [], set(adjacency)
    while remaining:
        stack, component = [remaining.pop()], set()
        while stack:
            point_id = stack.pop()
            component.add(point_id)
            for neighbour in adjacency.get(point_id, ()):
                if neighbour in remaining:
                    remaining.remove(neighbour)
                    stack.append(neighbour)
        locations = [list(map(float, boundary.GetPoint(point_id)))
                     for point_id in sorted(component)]
        extents = [
            max(point[axis] for point in locations) -
            min(point[axis] for point in locations)
            for axis in range(3)]
        nonzero = sorted(value for value in extents if value > 1e-12)
        span = (nonzero[-2] if len(nonzero) >= 2
                else nonzero[-1] if nonzero else 0.0)
        place = {point_id: at for at, point_id in enumerate(sorted(component))}
        openings.append({
            'span': span, 'locations': locations,
            'edges': [(place[one], place[other]) for one in place
                      for other in adjacency[one] if one < other]})
    return openings


def _left_open(polydata, fluid, gap: float) -> dict | None:
    """The widest opening the outside came in through, or ``None``.

    DP-7697. The outside reaches the back of the surface through an opening
    wider than *gap*, and the wrap closes round the sheet: a box without its
    top came back as a skin round five walls. An open edge alone is no such
    opening, as the rim of a flat plate or a hole that another part covers.
    The space across it has to be part of *fluid*, what the flood filled.
    """
    import numpy as np
    from vtkmodules.util.numpy_support import vtk_to_numpy

    openings = [item for item in _boundary_openings(polydata)
                if item['span'] > gap]
    if not openings:
        return None
    dims = np.array(fluid.GetDimensions())
    values = vtk_to_numpy(fluid.GetPointData().GetScalars()).reshape(dims[::-1])
    origin, spacing = np.array(fluid.GetOrigin()), np.array(fluid.GetSpacing())
    for item in sorted(openings, key=lambda each: -each['span']):
        rim = np.array(item['locations'])
        middle = rim.mean(axis=0)
        across = np.vstack([middle, (rim + middle) / 2])
        x, y, z = np.clip(np.rint((across - origin) / spacing).astype(int),
                          0, dims - 1).T
        if (values[z, y, x] > .5).any():
            return {'opening_span': item['span'], 'max_gap': gap,
                    'locations': item['locations'][:50]}
    return None


def _open_sentence(left_open: dict) -> str:
    return (f'An opening {left_open["opening_span"]:.4g} m wide was left '
            f'open, as it is wider than the maximum gap '
            f'({left_open["max_gap"]:.4g} m). The wrap is a skin round both '
            'sides of the surface, not a closed body. Close the opening '
            'first, or raise the maximum gap.')


def _repaint_patches(source, wrapped, radius: float):
    from vtkmodules.vtkCommonCore import vtkIntArray
    from vtkmodules.vtkCommonDataModel import vtkGenericCell, vtkStaticCellLocator
    array = source.GetCellData().GetArray('cadFaceId')
    if array is None:
        return {'method': 'nearest_projection', 'assigned': 0,
                'unassigned': wrapped.GetNumberOfCells(),
                'unassigned_fraction': 1.0, 'per_patch_cells': {},
                'per_patch_area': {}, 'source_patch_area': {},
                'per_patch_recovery_fraction': {},
                'normal_threshold_degrees': 60}
    locator = vtkStaticCellLocator()
    locator.SetDataSet(source)
    locator.BuildLocator()
    transferred = vtkIntArray()
    transferred.SetName('cadFaceId')
    counts, areas, unassigned, unassigned_area, total_area = {}, {}, 0, 0.0, 0.0
    new_skin = 0
    source_areas = {}
    for source_id in range(source.GetNumberOfCells()):
        patch_id = str(int(array.GetTuple1(source_id)))
        source_areas[patch_id] = (
            source_areas.get(patch_id, 0.0) + _cell_area(source.GetCell(source_id)))
    closest = [0.0, 0.0, 0.0]
    cell = vtkGenericCell()
    cell_id, sub_id, distance2 = __import__('vtk').mutable(0), __import__('vtk').mutable(0), __import__('vtk').mutable(0.0)
    for output_id in range(wrapped.GetNumberOfCells()):
        target = wrapped.GetCell(output_id)
        center = [sum(wrapped.GetPoint(target.GetPointId(j))[i]
                      for j in range(target.GetNumberOfPoints())) / target.GetNumberOfPoints()
                  for i in range(3)]
        locator.FindClosestPoint(center, closest, cell, cell_id, sub_id, distance2)
        output_normal = _cell_normal(target)
        source_normal = _cell_normal(cell)
        # CAD/tessellated inputs may carry globally reversed winding.  Patch
        # identity depends on the local tangent plane, so compare the unsigned
        # normal angle while orientation diagnostics remain a separate gate.
        normal_agrees = (output_normal is not None and source_normal is not None and
                         abs(sum(a * b for a, b in zip(output_normal, source_normal))) >= .5)
        value = (int(array.GetTuple1(int(cell_id)))
                 if float(distance2) <= radius * radius and normal_agrees else -1)
        # DP-7413. A triangle on a rounded edge follows neither side and is
        # reported as such, but it is still part of the surface it lies on.
        # Only skin with no surface near it (a closed opening) is new.
        if value < 0 and float(distance2) <= radius * radius:
            transferred.InsertNextValue(int(array.GetTuple1(int(cell_id))))
        else:
            new_skin += value < 0
            transferred.InsertNextValue(value)
        area = _cell_area(target)
        total_area += area
        if value < 0:
            unassigned += 1
            unassigned_area += area
        else:
            counts[str(value)] = counts.get(str(value), 0) + 1
            areas[str(value)] = areas.get(str(value), 0.0) + area
    wrapped.GetCellData().AddArray(transferred)
    total = max(1, wrapped.GetNumberOfCells())
    recovery = {
        patch_id: areas.get(patch_id, 0.0) / max(source_area, 1e-30)
        for patch_id, source_area in source_areas.items()}
    return {'method': 'nearest_projection', 'assigned': total - unassigned,
            'unassigned': unassigned, 'unassigned_fraction': unassigned / total,
            'new_skin': int(new_skin),
            'unassigned_area_fraction': unassigned_area / max(total_area, 1e-30),
            'per_patch_cells': counts, 'per_patch_area': areas,
            'source_patch_area': source_areas,
            'per_patch_recovery_fraction': recovery,
            'normal_threshold_degrees': 60}


def _cell_normal(cell):
    if cell.GetNumberOfPoints() < 3:
        return None
    a, b, c = (cell.GetPoints().GetPoint(index) for index in range(3))
    ab = tuple(b[i] - a[i] for i in range(3))
    ac = tuple(c[i] - a[i] for i in range(3))
    cross = (ab[1] * ac[2] - ab[2] * ac[1],
             ab[2] * ac[0] - ab[0] * ac[2],
             ab[0] * ac[1] - ab[1] * ac[0])
    length = sum(value * value for value in cross) ** .5
    return tuple(value / length for value in cross) if length > 1e-30 else None


def _cell_area(cell):
    if cell.GetNumberOfPoints() < 3:
        return 0.0
    a, b, c = (cell.GetPoints().GetPoint(index) for index in range(3))
    ab = tuple(b[i] - a[i] for i in range(3))
    ac = tuple(c[i] - a[i] for i in range(3))
    cross = (ab[1] * ac[2] - ab[2] * ac[1],
             ab[2] * ac[0] - ab[0] * ac[2],
             ab[0] * ac[1] - ab[1] * ac[0])
    return .5 * sum(value * value for value in cross) ** .5


def _boundary_samples(polydata, limit: int = 50) -> list[list[float]]:
    from vtkmodules.vtkFiltersCore import vtkFeatureEdges
    edges = vtkFeatureEdges()
    edges.SetInputData(polydata)
    edges.BoundaryEdgesOn()
    edges.NonManifoldEdgesOff()
    edges.FeatureEdgesOff()
    edges.ManifoldEdgesOff()
    edges.Update()
    result = edges.GetOutput()
    return [list(map(float, result.GetPoint(index)))
            for index in range(min(limit, result.GetNumberOfPoints()))]


def _deviation(source, wrapped, limit: int = 200_000) -> dict:
    from .facets import distance_to
    distances = []
    for left, right in ((source, wrapped), (wrapped, source)):
        implicit = distance_to(right)
        step = max(1, left.GetNumberOfPoints() // limit)
        distances.extend(abs(float(implicit.EvaluateFunction(left.GetPoint(index))))
                         for index in range(0, left.GetNumberOfPoints(), step))
    distances.sort()
    if not distances:
        return {'max': 0.0, 'p95': 0.0, 'sample_count': 0,
                'method': 'sampled_two_sided', 'histogram': [0] * 10}
    maximum = distances[-1]
    bins = [0] * 10
    if maximum > 0:
        for value in distances:
            bins[min(9, int(10 * value / maximum))] += 1
    else:
        bins[0] = len(distances)
    return {'max': maximum, 'p95': distances[int(.95 * (len(distances) - 1))],
            'sample_count': len(distances), 'method': 'sampled_two_sided',
            'histogram': bins}


def _new_skin_fraction(source, wrapped, threshold: float, limit: int = 10_000) -> float:
    from .facets import distance_to
    implicit = distance_to(source)
    step = max(1, wrapped.GetNumberOfPoints() // limit)
    distances = [abs(float(implicit.EvaluateFunction(wrapped.GetPoint(index))))
                 for index in range(0, wrapped.GetNumberOfPoints(), step)]
    return (sum(value > threshold for value in distances) / len(distances)
            if distances else 0.0)
