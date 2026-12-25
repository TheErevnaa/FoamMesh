"""``geometry.transform`` of a large geometry, beside the window (DP-8184).

VTK keeps every thread of its process waiting while it works, so a thread
does not free the window: MEASURED, moving a body of a million triangles held
it for 50 s in all, up to 4.6 s at a time. Of a large geometry the worker
process (``geometry.move_surfaces``) looks for the surfaces that would be
torn, finds the places that go along, writes the next revision of the files,
and moves the copies the window draws. The window then writes the list of the
files and the settings, so a move that is stopped before has changed nothing.

A geometry that is not large, and one whose worker could not be started or
died, is moved in this process, as before.
"""
from __future__ import annotations

import logging
import shutil
from pathlib import Path

import numpy as np

from foammesh.core.geometry import large_import, moves
from foammesh.core.geometry.store import GeometryArtifactStore
from foammesh.support.utils import replace_retrying

from . import geometry_moves
from .errors import PreconditionFailedError, ValidationFailedError

logger = logging.getLogger(__name__)

OPERATION = 'geometry.move_surfaces'
_REFUSALS = {kind.__name__: kind
             for kind in (PreconditionFailedError, ValidationFailedError)}


def is_large(entries) -> bool:
    try:
        return sum(Path(entry['artifact']).stat().st_size
                   for entry in entries) >= large_import.LARGE_BYTES
    except (KeyError, OSError, TypeError):
        return False


def shown(held, document, rows) -> dict:
    """``{path: the copy the window draws}`` of the surfaces *rows*."""
    out = {}
    for key in rows:
        path = (document.get('geometry') or {}).get(key, {}).get('path')
        try:
            data = held.geometryPolyData(path) if path else None
        except KeyError:
            continue
        if data is not None:
            out[path] = data
    return out


class _Files:
    """The files of what is moved, to have them back as they were.

    A move that was undone left its files, and this one writes the same
    names. Until it is settled they are kept, for the Redo.
    """

    def __init__(self, case_path, plan):
        store = GeometryArtifactStore(case_path)
        self._folders = [store.root / gid for gid in plan.what]
        self._kept = {}
        self._had = self._now()
        try:
            for gid, folder in zip(plan.what, self._folders):
                number = store._free_revision(plan.entries[gid])
                for path in list(folder.glob(f'rev{number}.*')):
                    aside = path.with_name(path.name + '.undone')
                    replace_retrying(path, aside)
                    self._kept[aside] = path
        except OSError:
            self.back()
            raise

    def _now(self) -> set:
        return {path for folder in self._folders for path in folder.glob('*')
                if path.is_file()}

    def back(self) -> None:
        """The move is not to be."""
        _remove(self._now() - self._had - set(self._kept))
        for aside, path in self._kept.items():
            if aside.exists():
                replace_retrying(aside, path)

    def settle(self) -> None:
        _remove(self._kept)


class Moved:
    """What the worker answered: the *entries* there are after the move, the
    ones that *moved*, their *places*, and what :func:`geometry_moves.follow`
    is given (*drawn*, *apart*)."""

    def __init__(self, before, told, drawn, files):
        self.moved = told['moved']
        made = {entry['geometry_id']: entry for entry in self.moved}
        self.entries = [made.get(entry['geometry_id'], entry)
                        for entry in before]
        self.places = told['places']
        self.apart = told['apart']
        self.drawn = drawn
        self.files = files


def _remove(paths) -> None:
    for path in paths:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            logger.warning('%s was left behind', path)


def run_move(case_path, db_yaml, plan, before, asked: dict, shown: dict
             ) -> Moved | None:
    """The move *plan* of the entries *before*; None when it is to be made in
    this process. Inside ``surface_work.at_work``.

    *asked* is what the operation was asked, *shown* ``{path: the copy the
    window draws}`` of the rows that move.
    """
    from foammesh.core.geometry import surface_work
    from foammesh.core.jobs import local_worker
    from foammesh.rendering import filter_process
    from foammesh.support import temp_folders

    try:
        files = _Files(case_path, plan)
    except OSError:
        logger.warning('the geometry is moved in the window', exc_info=True)
        return None
    folder = temp_folders.make('move')
    drawn: dict = {}
    done = False
    try:
        records = {}
        for index, (path, data) in enumerate(shown.items()):
            surface_work.check()
            record, arrays = filter_process.pack(data)
            _write(folder / f'was{index}', arrays)
            records[path] = record
        outcome = local_worker.run_worker_sync(
            OPERATION, {'case_path': str(case_path), 'db_yaml': db_yaml,
                        'parameters': {**asked, 'folder': str(folder),
                                       'shown': records}},
            group=f'move:{folder}', cancelled=surface_work.asked())
        surface_work.check()
        if outcome.status == local_worker.OVER_BUDGET:
            raise MemoryError(outcome.message)
        if not outcome.ok:
            logger.warning('the geometry is moved in the window: %s',
                           outcome.message)
            return None
        told = outcome.payload
        if 'refused' in told:
            kind, message, details = told['refused']
            raise _REFUSALS[kind](message, details=details)
        for index, path in enumerate(shown):
            surface_work.check()
            drawn[path] = (shown[path], _drawn(
                told['drawn'][path], _read(folder / f'now{index}')))
        for entry in told['moved']:
            # Read once, here: the pages that ask next find it kept.
            GeometryArtifactStore.entry_fingerprint(entry)
        plan.know(told['found'])
        done = True
        return Moved(before, told, drawn, files)
    finally:
        if not done:
            files.back()
        shutil.rmtree(folder, ignore_errors=True)


def _write(folder: Path, arrays) -> None:
    folder.mkdir()
    for index, array in enumerate(arrays):
        np.save(folder / f'{index}.npy', array)


def _read(folder: Path) -> list:
    return [np.load(folder / f'{index}.npy')
            for index in range(len(list(folder.glob('*.npy'))))]


def _drawn(record, arrays):
    from vtkmodules.vtkCommonDataModel import vtkPolyData

    from foammesh.db import file_db
    from foammesh.rendering import filter_process

    *arrays, text = arrays
    data = vtkPolyData()
    # A copy of its own: the arrays read go when this returns.
    data.DeepCopy(filter_process.unpack(record, arrays))
    file_db.keepShapeText(data, text.tobytes().decode('latin-1'))
    return data


# -- in the worker process --------------------------------------------------- #

def run(session, args: dict) -> dict:
    try:
        return _run(session, args['parameters'])
    except (PreconditionFailedError, ValidationFailedError) as error:
        return {'refused': [type(error).__name__, str(error),
                            dict(getattr(error, 'details', None) or {})]}


def _run(session, asked) -> dict:
    from foammesh.db import file_db
    from foammesh.rendering import filter_process

    store = GeometryArtifactStore(session.case_path)
    before = store.entries()
    held = session.state.db.checkout()
    document = held.data()
    plan = geometry_moves.Move(
        document, before, asked['operations'],
        geometry_id=asked['geometry_id'], rows=asked['rows'],
        whole_model=asked['whole_model'],
        domain=geometry_moves.domain_round(held))
    places, moved = plan.carry_out(store, save=False)
    made = {entry['geometry_id']: entry for entry in moved}
    after = [made.get(entry['geometry_id'], entry) for entry in before]
    folder, drawn = Path(asked['folder']), {}
    for index, (path, record) in enumerate(asked['shown'].items()):
        data = moves.moved_triangles(filter_process.unpack(
            record, _read(folder / f'was{index}')), plan.matrix)
        drawn[path], arrays = filter_process.pack(data)
        # Its text for the case file goes with it, as an import's does.
        _write(folder / f'now{index}', [*arrays, np.frombuffer(
            file_db.shapeText(data).encode('latin-1'), np.uint8)])
    return {'moved': moved, 'places': places, 'found': plan.found(),
            'drawn': drawn,
            'apart': geometry_moves.contacts(document, before, after)}
