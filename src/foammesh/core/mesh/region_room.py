"""How wide the space of a region is, and whether its cells fit (DP-8967).

An automatic cell size follows the box round the body, not its inside.
MEASURED on a bent pipe with a 20 mm bore: at 18 mm the mesh had 341 cells,
twice the volume of the pipe and lay partly outside it; at 9 mm it had one
cell; from 6.7 mm on it was the pipe.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path

logger = logging.getLogger(__name__)

#: With fewer cells than this over the widest place of a region
#: snappyHexMesh does not mesh its shape.
LEAST_ACROSS = 3
#: What is advised.
CELLS_ACROSS = 4
#: How the cause ends in `sentence`; what to do about it follows.
TOO_FEW = 'too few fit across it'


def _record(case_path) -> Path:
    return Path(case_path) / 'foammesh' / 'quality' / 'region_room.json'


def keep(case_path, asked: dict | None) -> None:
    """Keep what a run is started with, `sentence`'s ``regions``, ``cell`` and
    ``target``, for the check of its mesh: a size set later is not its."""
    path = _record(case_path)
    try:
        if asked is None:
            path.unlink(missing_ok=True)
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(asked), encoding='utf-8')
    except OSError as error:
        logger.warning('the cells of the run were not kept: %s', error)


def of_run(case_path) -> str:
    """`sentence` for the cells the last run was started with."""
    from foammesh.core.geometry import GeometryArtifactStore

    try:
        asked = json.loads(_record(case_path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return ''
    store = GeometryArtifactStore(case_path)
    try:
        return sentence([store._polydata(entry) for entry in store.entries()],
                        asked['regions'], asked['cell'], asked['target'])
    except Exception:                                       # noqa: BLE001
        logger.debug('The room of a region was not measured', exc_info=True)
        return ''


def _depth(surfaces, point) -> float:
    from vtkmodules.vtkFiltersCore import vtkImplicitPolyDataDistance

    nearest = float('inf')
    for surface in surfaces:
        judge = vtkImplicitPolyDataDistance()
        judge.SetInput(surface)
        nearest = min(nearest, abs(judge.EvaluateFunction(point)))
    return nearest


def width(surfaces, point, enough: float) -> float | None:
    """The width of the body round *point* at its widest place, ``None`` where
    no body is round it. *enough*: a wider space is not looked at further."""
    from vtkmodules.vtkFiltersCore import vtkAppendPolyData

    from foammesh.core.geometry.clear_point import _enclosed, inside_point

    surfaces = [each for each in surfaces if each is not None
                and each.GetNumberOfCells()]
    if not surfaces:
        return None
    room = 2 * _depth(surfaces, point)
    if room >= enough:
        return room
    # Files that close only together (an inlet, a wall, an outlet) are one.
    joined = vtkAppendPolyData()
    for surface in surfaces:
        joined.AddInputData(surface)
    joined.Update()
    body = next((each for each in (
        *sorted(surfaces, key=lambda each: each.GetLength()),
        joined.GetOutput()) if _enclosed(each, [point])[0]), None)
    if body is None:
        return None
    # The point may stand near a wall: the widest place counts.
    deepest = inside_point(body, widest=True)
    return max(room, 2 * deepest[1] if deepest else 0.0)


def sentence(surfaces, regions, cell: float, target: float) -> str:
    """What to set where the space of one of *regions*, ``(label, point)``,
    is too narrow for cells of *cell*; '' where none is. *target* is the base
    cell those cells are cut from."""
    from foammesh.core.display_unit import format_length

    enough = LEAST_ACROSS * cell
    for label, point in regions:
        wide = width(surfaces, point, enough)
        if wide is None or wide >= enough:
            continue
        size = float(f'{.95 * wide / CELLS_ACROSS * target / cell:.1e}')
        return (f'The space of region {label} is about '
                f'{format_length(float(f"{wide:.2g}"))} wide at its widest, '
                f'and the cells are {format_length(cell)}: {TOO_FEW}. '
                f'On Base Grid, set Target cell size to '
                f'{format_length(size)} or less. If another space was meant, '
                f'move the point on Regions.')
    return ''


def of_model(statistics: dict, intent: dict) -> str:
    """DP-9015. The same of a Gmsh run, from its own record: what to set
    where Target size was too large for the model as a whole; '' where not.

    Two things have to hold: fewer than three such cells fit along the
    longest side of the model, and the mesh has fewer than three across it.
    So a plate or a pipe at an ordinary size is not named, nor is a model
    that its curves or a local size resolved.
    """
    from foammesh.core.display_unit import format_length

    sizing, mesh = intent.get('sizing') or {}, statistics.get('mesh') or {}
    box = (statistics.get('import') or {}).get('boundingBox') or ()
    shape = intent.get('dimensionality') or {}
    if (len(box) != 6 or (intent.get('farfield') or {}).get('enabled')
            or shape.get('mode', 'three_d') != 'three_d'
            or mesh.get('dimension') != 3):
        return ''
    sides = [high - low for low, high in zip(box[:3], box[3:])]
    factor = float(sizing.get('sizeFactor') or 1)
    cell = float(sizing.get('targetSize') or 0) * factor
    volume, cells = float(mesh.get('volume') or 0), int(mesh.get('cells') or 0)
    if (min(sides) <= 0 or volume <= 0 or cells <= 0
            or max(sides) >= LEAST_ACROSS * cell):
        return ''
    # The width of a body of that volume and length.
    wide = min(min(sides), (volume / max(sides)) ** .5)
    # Layers are thin cells along a wall: with tetrahedra behind them, those
    # alone say how large the cells across the body are.
    tetrahedra = sum(
        count for name, count in (mesh.get('cellsByType') or {}).items()
        if name.startswith('Tetra'))
    edge = (volume / tetrahedra * 72 ** .5 if tetrahedra
            else volume / cells) ** (1 / 3)
    if wide >= LEAST_ACROSS * edge:
        return ''
    size = float(f'{.95 * wide / CELLS_ACROSS / factor:.1e}')
    return (f'The model is {format_length(float(f"{max(sides):.2g}"))} long '
            f'at most, and the cells asked for are {format_length(cell)}: '
            f'{TOO_FEW}. On Sizing, set Target size to '
            f'{format_length(size)} or less.')
