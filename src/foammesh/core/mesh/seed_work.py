"""What the viewport asks about a large surface, beside the window (DP-8152).

While a region's point is placed, the viewport has to know the inside of the
surfaces and the spaces of the domain. VTK keeps every thread of its process
waiting while it works, so of a surface of a million triangles the test alone
held the window for 1.6 s, and the labelling, though it runs in a thread, for
1.9 s in one piece and 15 s in all (measured). Of a large surface both are
worked out in a process of their own. The corners of the triangles are handed
to it and what it found is handed back, as plain arrays.

A surface that is not large, and one whose process could not be started or
died, is worked on in this process, as before.
"""
from __future__ import annotations

import logging
import shutil
import threading
from concurrent.futures import Future
from pathlib import Path

import numpy as np

logger = logging.getLogger(__name__)

OPERATION = 'geometry.seed_work'
#: Triangles of all the surfaces together: below it the inside/outside test
#: is made in under a fifth of a second.
LARGE_TRIANGLES = 100_000

#: The same of the files of a case, by their size.
LARGE_BYTES = 4 << 20

INSIDE, SPACES, SURFACES = 'inside', 'spaces', 'surfaces'
ROOM = 'room'


class Stopped(InterruptedError):
    """Nobody waits for the answer any more."""


def is_large(components) -> bool:
    return sum(int(surface.GetNumberOfCells()) for surface in components
               if surface is not None) >= LARGE_TRIANGLES


# -- surfaces as arrays ------------------------------------------------------ #

def arrays_of(surface) -> dict:
    """The corners and the polygons of *surface*, copied: a surface that is
    drawn stays with the thread that draws it."""
    from vtkmodules.util.numpy_support import vtk_to_numpy

    taken = {'points': vtk_to_numpy(surface.GetPoints().GetData())}
    for name, cells in (('polys', surface.GetPolys()),
                        ('strips', surface.GetStrips())):
        if cells is not None and cells.GetNumberOfCells():
            taken[f'{name}_offsets'] = vtk_to_numpy(cells.GetOffsetsArray())
            taken[f'{name}_corners'] = vtk_to_numpy(
                cells.GetConnectivityArray())
    return {name: np.array(array) for name, array in taken.items()}


def surface_of(arrays: dict):
    """The surface :func:`arrays_of` took."""
    from vtkmodules.util.numpy_support import (
        numpy_to_vtk, numpy_to_vtkIdTypeArray)
    from vtkmodules.vtkCommonCore import vtkPoints
    from vtkmodules.vtkCommonDataModel import vtkCellArray, vtkPolyData

    surface, points = vtkPolyData(), vtkPoints()
    points.SetData(numpy_to_vtk(np.ascontiguousarray(arrays['points']),
                                deep=1))
    surface.SetPoints(points)
    for name, put in (('polys', surface.SetPolys),
                      ('strips', surface.SetStrips)):
        if f'{name}_offsets' in arrays:
            cells = vtkCellArray()
            cells.SetData(*(numpy_to_vtkIdTypeArray(np.ascontiguousarray(
                arrays[f'{name}_{part}'], dtype=np.int64), deep=1)
                for part in ('offsets', 'corners')))
            put(cells)
    return surface


def _write(folder: Path, name: str, arrays: dict) -> None:
    for part, array in arrays.items():
        np.save(folder / f'{name}.{part}.npy', array)


def _read(folder: Path, name: str) -> dict:
    return {path.name.split('.')[1]: np.load(path)
            for path in folder.glob(f'{name}.*.npy')}


def _pieces_written(folder: Path, found) -> dict:
    """The pieces of a surface (DP-8119) as arrays; ``{number: shells}``."""
    from vtkmodules.util.numpy_support import vtk_to_numpy

    points, pieces, shells = found
    if pieces:
        _write(folder, 'pieces', {
            'points': vtk_to_numpy(points.GetData()),
            'bounds': np.array([bounds for bounds, _triangles in pieces]),
            'counts': np.array([len(held) for _bounds, held in pieces]),
            'triangles': np.concatenate([held for _bounds, held in pieces])})
    for index, held in shells.items():
        for number, shell in enumerate(held):
            _write(folder, f'piece{index}-{number}', arrays_of(shell))
    return {str(index): len(held) for index, held in shells.items()}


def _pieces_read(folder: Path, shells: dict) -> tuple:
    arrays = _read(folder, 'pieces')
    if not arrays:
        return None, [], {}
    return (surface_of({'points': arrays['points']}).GetPoints(),
            [(tuple(bounds.tolist()), held) for bounds, held in zip(
                arrays['bounds'], np.split(
                    arrays['triangles'], np.cumsum(arrays['counts'])[:-1]))],
            {int(index): [surface_of(_read(folder, f'piece{index}-{number}'))
                          for number in range(count)]
             for index, count in shells.items()})


# -- in the window ----------------------------------------------------------- #

def start(work, *args) -> Future:
    """*work* in a thread of its own: it only waits for its process, and the
    thread VTK works in stays free. A program that ends does not wait for it."""
    future = Future()
    future.set_running_or_notify_cancel()

    def run():
        try:
            future.set_result(work(*args))
        except BaseException as error:  # noqa: BLE001 - told by the future
            future.set_exception(error)

    threading.Thread(target=run, name='seed-work', daemon=True).start()
    return future


def _asked(ask, case_path, cancelled, give, take, **parameters):
    """*take* of what the process answers; None when it did not."""
    from foammesh.core.geometry import surface_work
    from foammesh.core.jobs import local_worker
    from foammesh.support import temp_folders

    folder = temp_folders.make('seed')
    try:
        with surface_work.at_work(case_path or folder, cancelled):
            give(folder)
            outcome = local_worker.run_worker_sync(
                OPERATION, {'parameters': {
                    'ask': ask, 'folder': str(folder), **parameters}},
                group=f'seed:{folder}', cancelled=surface_work.asked())
            surface_work.check()
            if outcome.ok:
                return take(folder, outcome.payload)
    except surface_work.SurfaceWorkStopped as error:
        raise Stopped(str(error)) from error
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    logger.warning('the surface is worked on in the window: %s',
                   outcome.message)
    return None


def _given(parts):
    def give(folder):
        for index, arrays in enumerate(parts):
            _write(folder, f'part{index}', arrays)
    return give


def classifier(parts, case_path, cancelled):
    """The :class:`~.seed_classifier.SeedClassifier` of the surfaces *parts*
    are the arrays of, ready to be asked."""
    from .seed_classifier import SeedClassifier

    def take(folder, told):
        surfaces = [surface_of(_read(folder, name)) for name in told['names']]
        return SeedClassifier.of(
            surfaces[0], [surfaces[index] for index in told['closed']],
            told['tolerance'], _pieces_read(folder, told['shells']))

    found = _asked(INSIDE, case_path, cancelled, _given(parts), take)
    if found is None:
        found = SeedClassifier([surface_of(arrays) for arrays in parts])
    return found.ready()


def spaces(parts, box, case_path, cancelled, **options):
    """``fluid_regions.run_detection`` of the same surfaces."""
    from . import fluid_regions, fluid_spaces

    def take(folder, told):
        field = fluid_spaces.FluidSpaces.load(folder / 'field.npz')
        if field is None:
            raise OSError('the labelled domain could not be read')
        field.surface_key = told['surface_key']
        field.from_cache = told['from_cache']
        return field.judge_by(surface_of(_read(folder, 'walls')))

    domain = getattr(box, 'domain', None)
    found = _asked(
        SPACES, case_path, cancelled, _given(parts), take, box=list(box),
        blocks=(None if fluid_spaces.domain_key(domain) is None
                else [[[float(value) for value in corner] for corner in block]
                      for block in domain.blocks]),
        options={name: str(value) if isinstance(value, Path) else value
                 for name, value in options.items()})
    if found is not None:
        return found
    return fluid_regions.run_detection(
        [surface_of(arrays) for arrays in parts], box, cancelled=cancelled,
        **options)


def surfaces(field, labels, case_path, cancelled) -> dict:
    """``field.surfaces(labels)``, kept in *field* as that keeps them."""
    def take(folder, told):
        return ({label: surface_of(_read(folder, f'space{label}'))
                 for label in told['labels']}, told['boxed'])

    found = _asked(SURFACES, case_path, cancelled,
                   lambda folder: field.save(folder / 'field.npz'), take,
                   labels=list(labels))
    if found is None:
        return field.surfaces(labels, cancelled=cancelled)
    return field.keep_surfaces(*found)


#: The last distances :func:`room` was told, by the point and the files.
_rooms: dict = {}
_rooms_lock = threading.Lock()
_ROOMS_KEPT = 64


def room(point, paths, case_path) -> float | None:
    """The distance from *point* to the nearest surface of the STL files
    *paths*; None when they are not large, or their process did not answer.
    MEASURED: reading a million triangles for it, as the dictionaries of a
    run were written, held the window for 4 s. They ask it a dozen times, 46 s
    in all, so an answer is kept while the point and the files are the same.
    A Cancel of the work it is asked in (``surface_work.at_work``) ends it."""
    from foammesh.core.geometry import surface_work

    point = tuple(float(value) for value in point)
    try:
        found = [(str(path), Path(path).stat()) for path in paths]
    except OSError:
        return None
    if sum(state.st_size for _path, state in found) < LARGE_BYTES:
        return None
    key = point, tuple((path, state.st_mtime_ns, state.st_size)
                       for path, state in found)
    with _rooms_lock:
        if key in _rooms:
            return _rooms[key]
    answer = _asked(ROOM, case_path, surface_work.asked(),
                    lambda folder: None, lambda folder, told: told[ROOM],
                    point=list(point), paths=[path for path, _state in found])
    if answer is not None:
        with _rooms_lock:
            while len(_rooms) >= _ROOMS_KEPT:
                del _rooms[next(iter(_rooms))]
            _rooms[key] = answer
    return answer


# -- in the worker process --------------------------------------------------- #

def run(args: dict) -> dict:
    from . import fluid_spaces
    from .domain_box import BLOCKS, DomainBox
    from .seed_classifier import SeedClassifier

    asked = args['parameters']
    folder = Path(asked['folder'])
    if asked['ask'] == ROOM:
        return {ROOM: min(
            (abs(float(distance(asked['point'])))
             for distance in map(_distance_in, asked['paths']) if distance),
            default=None)}
    if asked['ask'] == SURFACES:
        field = fluid_spaces.FluidSpaces.load(folder / 'field.npz')
        built = field.surfaces(asked['labels'])
        for label, surface in built.items():
            _write(folder, f'space{label}', _drawn(surface))
        return {'labels': list(built),
                'boxed': [label for label in built if field.boxed(label)]}
    parts, index = [], 0
    while arrays := _read(folder, f'part{index}'):
        parts.append(surface_of(arrays))
        index += 1
    if asked['ask'] == INSIDE:
        found = SeedClassifier(parts)
        surfaces, closed = found.surfaces()
        for index, surface in enumerate(surfaces):
            _write(folder, f'surface{index}', arrays_of(surface))
        return {'names': [f'surface{index}' for index in range(len(surfaces))],
                'closed': closed, 'tolerance': found.tolerance,
                'shells': _pieces_written(folder, found.pieces.found())}
    domain = asked['blocks'] and DomainBox(
        tuple(asked['box']), BLOCKS, blocks=asked['blocks'], cuboid=False)
    field = fluid_spaces.detect(parts, tuple(asked['box']), domain=domain,
                                **asked['options'])
    field.save(folder / 'field.npz')
    _write(folder, 'walls', arrays_of(field.walls))
    return {'surface_key': field.surface_key, 'from_cache': field.from_cache}


def _distance_in(path):
    from vtkmodules.vtkIOGeometry import vtkSTLReader

    from foammesh.core.geometry.exact_points import with_exact_points
    from foammesh.core.geometry.facets import distance_to

    reader = vtkSTLReader()
    reader.SetFileName(path)
    reader.Update()
    surface = with_exact_points(reader.GetOutput(), path)       # DP-9467
    return (distance_to(surface).EvaluateFunction
            if surface.GetNumberOfPoints() else None)


def _drawn(surface) -> dict:
    """A space without a cell has no points either."""
    from vtkmodules.vtkCommonCore import vtkPoints

    if surface.GetPoints() is None:
        surface.SetPoints(vtkPoints())
    return arrays_of(surface)


__all__ = ['LARGE_TRIANGLES', 'Stopped', 'arrays_of', 'classifier',
           'is_large', 'room', 'spaces', 'start', 'surface_of', 'surfaces']
