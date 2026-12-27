"""How many cells castellation starts from, and the RAM it needs. Plan 37 #7.

MEASURED: a 0.5 x 0.5 x 0.15 m quadcopter in the default snappy far field at
a 20 mm target wrote 5.9 M background cells. The legacy castellation page
multiplied the stored ``numCells`` -- which the target-size mode does not
read -- and said about 1,000, and the guided pages said nothing at all;
castellation ran for over 50 minutes and failed.

One answer for every page: the case builder's own `background_plan`, the
background it will write (the coarse far field plus the box around the
bodies refined back to the target), and the snappy bytes a cell from
``resource_budget``. A count over the free RAM is a warning -- the product
never refuses on a cell count (user rule 2026-10-01); only the RAM check at
launch may stop a run.
"""
from __future__ import annotations

import math
from dataclasses import dataclass

from foammesh.core import display_unit

#: DP-7993. A mesh of so few cells or fewer, cut from a base grid of FEW_OF
#: times as many or more, is probably not of the space that was meant.
FEW_CELLS = 100
FEW_OF = 100


@dataclass(frozen=True)
class BackgroundEstimate:
    #: Where the block comes from: blocks, hex6, farfield or geometry.
    source: str
    #: Cells castellation starts from, before surface refinement.
    cells: int
    #: Cells the block alone holds.
    block_cells: int
    #: Cells the far field would have held filled at the target size.
    uniform_cells: int
    #: The background cell edge (the coarse cell in a coarsened far field).
    cell: float | None
    #: The cell edge around the bodies -- the target -- when coarsened.
    near_cell: float | None
    #: Levels the far field is coarsened by (0: not coarsened).
    level: int
    #: Peak RAM castellation needs for ``cells``.
    ram_bytes: int
    #: Physical RAM free when the estimate was made (0: unknown).
    available_bytes: int
    #: Longest background cell edge over the shortest (0: not known, as for
    #: hand-written blocks).
    aspect_ratio: float = 0.0
    #: DP-2400. Whether the background cells are strongly anisotropic
    #: (`core.mesh.sizing.background_estimate`'s own test, ratio above 3).
    anisotropic: bool = False
    #: Plan 56. Where the limit is set when WSL's own memory is the one that
    #: binds ('' when it is this machine's free RAM).
    limit_place: str = ''
    #: Plan 58. The fine zone the grid is written with ('' when none), and
    #: the largest cell its graded bands reach.
    method: str = ''
    largest_cell: float | None = None
    #: DP-7026. What the writer will warn about the zone or the grading, in
    #: its own words: until the run it was said in no place a user reads.
    notes: tuple = ()
    #: DP-8382. What a Target cell size left on Auto comes to here.
    auto_cell: float | None = None

    @property
    def over_ram(self) -> bool:
        return self.available_bytes > 0 and self.ram_bytes > self.available_bytes


#: The writer's warnings this page repeats (DP-7026).
NOTED = ('base_grid.fine_zone.', 'base_grid.grading.')


def estimate(db, geometry_bounds, *, available_bytes: int | None = None
             ) -> BackgroundEstimate | None:
    """The background the writer will write for ``db`` around the surfaces'
    extent ``geometry_bounds`` (six numbers), or ``None`` when it cannot be
    counted (no case, no geometry, a value the writer would refuse)."""
    from foammesh.core.geometry import BBox
    from foammesh.openfoam.case_builder import CaseBuilder
    from foammesh.support import resource_budget

    if db is None:
        return None
    try:
        bbox = None if geometry_bounds is None else BBox(
            *(float(value) for value in geometry_bounds))
        builder = CaseBuilder(db, bbox)
        plan = builder.background_plan()
    except Exception:                                       # noqa: BLE001
        return None
    try:
        builder.block_mesh_dict()
    except Exception:                                       # noqa: BLE001
        pass                # refused at the run; the page says that itself
    notes = tuple(dict.fromkeys(
        item['message'] for item in builder.warnings
        if item['code'].startswith(NOTED)))
    cells = int(plan.get('estimate') or 0)
    ratio, anisotropic = _anisotropy(plan)
    level = int(plan.get('level') or 0)
    cell = _plan_cell(plan)
    limit_place = ''
    if available_bytes is None:
        available_bytes, limit_place = resource_budget.mesher_memory_now()
    return BackgroundEstimate(
        source=str(plan.get('source') or ''), cells=cells,
        block_cells=int(plan.get('block_cells') or 0),
        uniform_cells=int(plan.get('uniform_cells') or cells),
        cell=float(cell) if cell else None,
        near_cell=float(cell) / 2 ** level if cell and level else None,
        level=level,
        ram_bytes=resource_budget.mesher_memory_needed('snappy', cells),
        available_bytes=int(available_bytes or 0),
        aspect_ratio=ratio, anisotropic=anisotropic, limit_place=limit_place,
        method=str(plan.get('method') or ''), largest_cell=plan.get('largest'),
        notes=notes, auto_cell=auto_target_cell(db, geometry_bounds))


def auto_target_cell(db, geometry_bounds) -> float | None:
    """DP-8382. The size a Target cell size left on Auto comes to, as the
    writer works it out: from the block with its standoff, its Hex6 or its
    Outer domain, or from the fine zone, and not from the bare model.

    DP-8354. A Hex6 keeps its corners, so whole cells fill it at another size
    than was aimed at (4.44 mm for 4.5). Where Auto is in force the answer is
    the cell the grid has, its longest edge, as the estimate says it."""
    from foammesh.core.geometry import BBox
    from foammesh.openfoam.case_builder import CaseBuilder

    try:
        builder = CaseBuilder(db, None if geometry_bounds is None else BBox(
            *(float(value) for value in geometry_bounds)))
        if (builder._target_mode() and builder._typed_target() is None
                and builder._authored_background() is None):
            made = base_cell(db, geometry_bounds)
            if made is not None:
                return max(made)
        return float(builder._auto_target_cell_size(
            builder._effective_bbox()))
    except Exception:                                       # noqa: BLE001
        return None


def base_cell(db, geometry_bounds) -> tuple[float, float, float] | None:
    """The cell the refinement levels are counted from, per axis in metres.

    DP-8303. The one answer for whoever shows or uses it: read off the block
    the case builder writes, so the Mesh size choice behind an Auto size, the
    standoff, a Hex6, the fine zone and the Outer domain are all in it. Where
    the far field is meshed coarser it is the cell around the bodies, since
    the levels are raised by as much. For blocks written by hand it is their
    finest cell. ``None`` when the writer could not make the block.
    """
    from foammesh.core.geometry import BBox
    from foammesh.core.mesh import fine_zone
    from foammesh.core.mesh.domain_box import authored_base_cell
    from foammesh.openfoam.case_builder import CaseBuilder

    if db is None:
        return None
    try:
        authored = authored_base_cell(db)
        if authored is not None:
            return authored
        bounds = (None if geometry_bounds is None else
                  tuple(float(value) for value in geometry_bounds))
        if bounds is not None and any(
                bounds[2 * axis] > bounds[2 * axis + 1] for axis in range(3)):
            return None                 # nothing is imported yet
        plan = CaseBuilder(
            db, None if bounds is None else BBox(*bounds)).background_plan()
        if plan.get('method') == fine_zone.BANDS:
            cell = (float(plan['cell']),) * 3
        else:
            block, counts = plan['block'], plan['counts']
            share = 2.0 ** int(plan.get('level') or 0)
            cell = tuple((block[2 * axis + 1] - block[2 * axis])
                         / counts[axis] / share for axis in range(3))
    except Exception:                                       # noqa: BLE001
        return None
    return cell if all(
        math.isfinite(size) and size > 0 for size in cell) else None


def _plan_cell(plan) -> float | None:
    """The longest edge of the block's own cells. DP-8354: read off its whole
    counts; a coarsened Hex6 was planned at a size its corners do not give."""
    from foammesh.core.mesh import fine_zone

    block, counts = plan.get('block'), plan.get('counts')
    if not block or not counts or plan.get('method') == fine_zone.BANDS:
        return plan.get('cell')
    return max((block[2 * axis + 1] - block[2 * axis]) / counts[axis]
               for axis in range(3))


def _anisotropy(plan) -> tuple[float, bool]:
    """DP-2400. The legacy base-grid page judged the block against its
    counts with `sizing.background_estimate`; the plan holds both."""
    from foammesh.core.mesh import sizing

    block, counts = plan.get('block'), plan.get('counts')
    if not block or not counts or plan.get('largest'):
        # Graded bands are stretched on purpose (Plan 58); a span over its
        # count is no cell there.
        return 0.0, False
    try:
        found = sizing.background_estimate(
            tuple(float(value) for value in block),
            tuple(int(value) for value in counts))
    except (TypeError, ValueError, ZeroDivisionError):
        return 0.0, False
    return float(found['aspect_ratio']), bool(found['anisotropic'])


def _length(value: float) -> str:
    # DP-8009. In the project's unit, as the fields beside it.
    text = display_unit.short_length(value, elsewhere=True)
    if text is not None:
        return text
    if value >= 1:
        return f'{value:.3g} m'
    return f'{value * 1000:.3g} mm'


#: DP-2401. Share of maxGlobalCells the starting cells may take before the
#: castellation page says so (legacy `_updateCellRisk`).
BUDGET_SHARE = 0.5


def describe(found: BackgroundEstimate | None, *,
             max_global_cells: int | None = None) -> str:
    """The sentences every page shows; a warning, never a refusal.

    *max_global_cells* is the user's own ``maxGlobalCells``, given by the
    castellation page only. At half of it the page says how little budget
    refinement has left. It is an advisory: nothing is capped or refused
    (user rule 2026-10-01).
    """
    from foammesh.support.resource_budget import format_bytes

    if found is None:
        return 'Cell-count estimate unavailable until the geometry is loaded.'
    lines = []
    if found.cell and (found.largest_cell or 0) > 1.01 * found.cell:
        lines.append(
            'The fine zone holds {0} cells; they grow to {1} outside '
            'it.'.format(_length(found.cell), _length(found.largest_cell)))
    elif found.method and found.level and found.cell and found.near_cell:
        lines.append(
            'Meshed at {0} ({1} {3} coarser) outside the fine zone, and '
            'refined back to {2} inside it.'.format(
                _length(found.cell), found.level, _length(found.near_cell),
                'level' if found.level == 1 else 'levels'))     # DP-9301
    elif found.level and found.cell and found.near_cell:
        lines.append(
            'Far field meshed at {0} ({1} {3} coarser); the box around the '
            'bodies is refined back to {2}.'.format(
                _length(found.cell), found.level, _length(found.near_cell),
                'level' if found.level == 1 else 'levels'))     # DP-9301
    elif found.cell:
        lines.append(f'Background cell: {_length(found.cell)}.')
    lines.append(
        'Castellation starts from about {0:,} cells before surface '
        'refinement and needs at least {1} of RAM.'.format(
            found.cells, format_bytes(found.ram_bytes)))
    if found.method and found.uniform_cells > found.cells:
        lines.append('Filled at the target size the block would have held '
                     '{0:,} cells.'.format(found.uniform_cells))
    elif found.level and found.uniform_cells > found.cells:
        lines.append('Filled at the target size the far field would have '
                     'held {0:,} cells.'.format(found.uniform_cells))
    lines.extend(f'Warning: {note}.' for note in found.notes)
    if found.anisotropic:
        lines.append(
            'Warning: background cells are strongly anisotropic (the longest '
            'cell edge is {0:.3g} times the shortest). Change the cell counts '
            'or the target size to make them closer to cubes.'.format(
                found.aspect_ratio))
    if (max_global_cells and max_global_cells > 0
            and found.cells / max_global_cells >= BUDGET_SHARE):
        lines.append(
            'maxGlobalCells is {0:,} and the background alone is about '
            '{1:,} cells. Warning: refinement has little remaining '
            'global-cell budget. Raise maxGlobalCells if the mesh is meant '
            'to be that large.'.format(max_global_cells, found.cells))
    warning = memory_warning(found)
    if warning:
        lines.append(warning)
    return '\n'.join(lines)


def uncountable(found: BackgroundEstimate | None) -> str:
    """Why OpenFOAM cannot make this block at all; '' when it can.

    DP-7665. Its cell numbers end at 2,147,483,647 whatever the memory, so
    this is no limit on size. ``SAFE_MAX_CELLS`` is the largest count FoamMesh
    writes for a mesher.
    """
    from foammesh.support.resource_budget import SAFE_MAX_CELLS

    if found is None or found.block_cells <= SAFE_MAX_CELLS:
        return ''
    size = (f' at a cell size of {_length(found.cell)}' if found.cell else '')
    return (f'The base grid would have {found.block_cells:,} cells{size}. '
            'OpenFOAM can number about 2 billion, so it cannot make '
            'it. Check the cell size and its unit in the Base grid step, and '
            'set a larger cell or a smaller far field.')


def memory_warning(found: BackgroundEstimate | None) -> str:
    """Said before a run that needs more RAM than the mesher has; '' when it
    fits. It names WSL's limit and where it is set when that one binds."""
    from foammesh.support.resource_budget import format_bytes

    if found is None or not found.over_ram:
        return ''
    if found.limit_place:
        return (
            'Warning: that is more than the {0} of RAM WSL has free for the '
            'mesher; castellation may run for hours or fail. {1} A larger '
            'target cell size or a smaller far field keeps it in '
            'memory.'.format(format_bytes(found.available_bytes),
                             found.limit_place))
    return ('Warning: that is more than the {0} of RAM free now; castellation '
            'may run for hours or fail. A larger target cell size or a '
            'smaller far field keeps it in memory.'.format(
                format_bytes(found.available_bytes)))
