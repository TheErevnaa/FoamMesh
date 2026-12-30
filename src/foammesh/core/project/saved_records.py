"""DP-8156. The records of a case as they were when it was last saved.

A save writes the settings. The geometry, the finished steps, the build steps,
the named groups and the size field are files
of their own, written the moment something is done. Closing without saving
gave back the settings alone: a body scaled by 2 stayed scaled beside the size
it had before. So a save keeps these files too, in the ``autosave`` folder of
the case (never part of a copy or of a project file), and they go back with
the settings:

* closed without saving: back to the last save;
* a stopped session whose work waits for an answer: what it left is set
  aside, the case shows the last save, and "recover" brings the work back.

A case that was never saved has nothing kept, and stays as it is.

Small records are copied. A geometry or a size field is linked (the same file
under a second name), so a save costs no time and no disk, and a file that is
deleted or replaced afterwards is still there. A link shares its content, so
whoever writes into such a file where it stands calls
``support.utils.own_file`` first; one that was changed all the same is seen by
its time, and nothing is put back from it.

The mesh is not among them, so the steps go back only beside the mesh they
were saved with.
"""
from __future__ import annotations

import filecmp
import json
import logging
import os
import re
import shutil
import threading
from pathlib import Path
from uuid import uuid4

from foammesh.support.utils import replace_retrying

from .journal import AUTOSAVE_DIR

logger = logging.getLogger(__name__)

FOLDER = 'saved'
INDEX = 'index.json'
LEFT = 'left'
#: Says that the saved records are being put back: finished at the next open.
UNFINISHED = 'putting-back'
VERSION = 1

MANIFEST = 'geometry/manifest.json'
_GMSH = ('build_steps.json', 'build_replaced.json', 'boundary_roles.json',
         'own_groups.json', 'shared_groups.json', 'selections.json',
         'geometry_kernel.json', 'couplings.json', 'session.log.jsonl',
         'script.calls.jsonl')
_ALONE = (*(f'gmsh/{name}' for name in _GMSH), 'sizing/proposals.json',
          'region_places.json')
_TREES = ('geometry', 'sizing/field')
#: DP-9498. What a copy without a mesh is given: ``couplings.json`` speaks of
#: a mesh, and the proposals are copied beside these.
_OF_THE_MODEL = (*(f'gmsh/{name}' for name in _GMSH
                   if name != 'couplings.json'), 'region_places.json')
#: DP-9497. The records a person makes, each with the part of a project file
#: a question names it as. The rest are written by the program as well (the
#: logs of the session, the names it takes from the geometry).
OWN_RECORDS = {
    'gmsh/build_steps.json': 'geometry',
    'gmsh/boundary_roles.json': 'settings',
    'gmsh/own_groups.json': 'settings',
    'gmsh/selections.json': 'settings',
    'gmsh/geometry_kernel.json': 'settings',
    'sizing/proposals.json': 'settings',
    'region_places.json': 'settings',
    'workflow/completion-locks.json': 'settings'}
_STEPS = re.compile(
    r'^workflow/([^/]+-(tasks|publications)|completion-locks)\.json$')
_PUBLISHED = re.compile(r'^workflow/[^/]+-publications\.json$')
#: Where linking is impossible, no more than this is copied at a save.
COPIED_AT_MOST = 256 * 1024 * 1024
#: What a person knows of the records that only make sense together.
_NAMES = {'workflow': 'the finished steps',
          'gmsh': 'the build steps, groups and selections of the model',
          'sizing': 'the size field',
          'region_places.json': 'the place of the region point'}


def what_it_says(name: str, content: bytes):
    """What the record *name* of :data:`OWN_RECORDS` says, to be compared;
    None when that is nothing, as when there is no such file."""
    try:
        document = json.loads(content)
    except ValueError:
        return content
    if isinstance(document, dict):
        if name.endswith('completion-locks.json'):
            # Which steps are finished, not when and how often.
            document = {'locked': sorted(document.get('locked') or ())}
        document = {key: value for key, value in document.items()
                    if key != 'schema_version' and value}
    return json.dumps(document, sort_keys=True) if document else None


def copy_model_records(case_path, target_case) -> None:
    """DP-9498. What a person built, named and picked in the model of a case
    goes into a copy of it that has no mesh."""
    source, target = (Path(case) / 'foammesh'
                      for case in (case_path, target_case))
    for name in _OF_THE_MODEL:
        if (source / name).is_file():
            (target / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source / name, target / name)


def _signature(path: Path):
    try:
        found = path.stat()
    except OSError:
        return None
    return [found.st_size, found.st_mtime_ns]


def _is_record(relative: str) -> bool:
    return relative.endswith(('.json', '.jsonl'))


def _group(relative: str) -> str:
    """The records that only make sense together."""
    return relative.split('/', 1)[0]


def _read(path: Path) -> dict:
    try:
        document = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    return document if isinstance(document, dict) else {}


def _write(path: Path, document: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f'{path.name}.tmp')
    temporary.write_text(json.dumps(document, sort_keys=True), encoding='utf-8')
    replace_retrying(temporary, path)


def merged(base, left, now):
    """*left* and *now*, which both began as *base*, in one document. Where
    both changed the same thing, *now* stays."""
    if left == base or left == now:
        return now
    if now == base:
        return left
    if isinstance(base, dict) and isinstance(left, dict) and isinstance(now, dict):
        nothing = object()
        answer = {}
        for key in [*now, *(key for key in left if key not in now)]:
            value = merged(base.get(key, nothing), left.get(key, nothing),
                           now.get(key, nothing))
            if value is not nothing:
                answer[key] = value
        return answer
    rows = [_by_id(value) for value in (base, left, now)]
    if all(row is not None for row in rows):
        return list(merged(*rows).values())
    return now


def _by_id(value):
    if not isinstance(value, list) or not all(
            isinstance(item, dict) and item.get('geometry_id') for item in value):
        return None
    return {item['geometry_id']: item for item in value}


class SavedRecords:
    """The kept records of one open case."""

    def __init__(self, case_path, storage_path, settings_file):
        self.case_path = Path(case_path)
        self.root = self.case_path / 'foammesh'
        self.settings_file = Path(settings_file)
        self.folder = Path(storage_path) / AUTOSAVE_DIR / FOLDER
        self._lock = threading.RLock()
        #: DP-8169. The records in the case are the last ones a person left
        #: there, and none of them were declined.
        self.stands = False
        #: DP-9525. The mesh in the case is not the one these were saved with.
        self.other_mesh = False

    @classmethod
    def attach(cls, db, case_path, storage_path) -> 'tuple[SavedRecords, bool]':
        """The keeper of the open case, and whether it is new to it: a
        project may be attached again."""
        held = getattr(db, 'savedRecords', None)
        made = cls(case_path, storage_path, db._path)        # noqa: SLF001
        if held is not None and held.folder == made.folder:
            return held, False
        db.savedRecords = made
        return made, True

    def of(self, settings_file) -> bool:
        """Whether *settings_file* is the one of this case (not a copy's)."""
        return settings_file is not None and os.path.normcase(
            os.path.abspath(settings_file)) == os.path.normcase(
                os.path.abspath(self.settings_file))

    # -- what is there ------------------------------------------------------ #

    def _live(self) -> dict:
        """``{name: [size, time]}`` of the records in the case now."""
        found = {}

        def add(path):
            signature = _signature(path)
            if signature is not None:
                found[path.relative_to(self.root).as_posix()] = signature
        for name in _ALONE:
            add(self.root / name)
        for tree in _TREES:
            for folder, folders, names in os.walk(self.root / tree):
                folders[:] = [name for name in folders
                              if not name.startswith(('.', '_'))]
                for name in names:
                    if not name.endswith('.tmp'):
                        add(Path(folder) / name)
        try:
            steps = [item.name for item in os.scandir(self.root / 'workflow')]
        except OSError:
            steps = ()
        for name in steps:
            if _STEPS.match(f'workflow/{name}'):
                add(self.root / 'workflow' / name)
        return found

    def _mesh(self) -> list:
        mesh = self.case_path / 'constant' / 'polyMesh'
        try:
            return sorted([item.name, *(_signature(Path(item.path)) or ())]
                          for item in os.scandir(mesh) if item.is_file())
        except OSError:
            return []

    # -- keeping ------------------------------------------------------------ #

    def _index(self) -> dict:
        return _read(self.folder / INDEX)

    def _kept(self) -> dict | None:
        """What was kept with the settings file as it is on disk."""
        index = self._index()
        if index.get('version') != VERSION:
            return None
        settings = _signature(self.settings_file)
        state = index.get('state') or {}
        if settings is not None and state.get('settings') == settings:
            return state
        # The program ended between the settings and the end of its save.
        return index.get('next') or None

    def _store(self, source: Path, copy: bool, left: list) -> str | None:
        """*source* under a name of its own in the folder, or None."""
        name = uuid4().hex
        target = self.folder / name
        if not copy:
            try:
                os.link(source, target)
                return name
            except OSError:
                size = source.stat().st_size
                if size > left[0]:
                    return None
                left[0] -= size
        shutil.copy2(source, target)
        return name

    def _taken(self, known: dict) -> dict:
        """The records of now, each in the folder; *known* ones are not
        written again."""
        self.folder.mkdir(parents=True, exist_ok=True)
        files, room = {}, [COPIED_AT_MOST]
        for name, signature in self._live().items():
            before = known.get(name)
            if before is not None and before[:2] == signature:
                files[name] = before
                continue
            try:
                stored = self._store(self.root / name, _is_record(name), room)
            except FileNotFoundError:           # replaced at this moment
                continue
            files[name] = [*(_signature(self.folder / stored)
                             if stored else signature), stored]
        return files

    def prepare(self) -> None:
        """Keep the records of now for the settings about to be written."""
        with self._lock:
            index = self._index()
            state = self._kept()
            _write(self.folder / INDEX, {
                'version': VERSION, 'state': state,
                'next': {'files': self._taken((state or {}).get('files') or {}),
                         'mesh': self._mesh()},
                LEFT: index.get(LEFT) or []})

    def commit(self) -> None:
        """The settings are written: what was prepared belongs to them."""
        with self._lock:
            index = self._index()
            state = index.get('next')
            if state is None:
                return
            state['settings'] = _signature(self.settings_file)
            _write(self.folder / INDEX, {
                'version': VERSION, 'state': state, LEFT: index.get(LEFT) or []})
            self._finished()
            self._sweep()

    def keep(self) -> None:
        """Keep the records of now beside the settings as they are saved."""
        with self._lock:
            state = self._kept()
            if state is not None and state.get('settings') is not None and (
                    {name: row[:2] for name, row in state['files'].items()}
                    == self._live() and state.get('mesh') == self._mesh()):
                return
            self.prepare()
            self.commit()

    def _sweep(self) -> None:
        """Drop the files no kept state names any more."""
        index = self._index()
        named = {INDEX, UNFINISHED}
        for rows in ((index.get('state') or {}).get('files') or {},
                     (index.get('next') or {}).get('files') or {},
                     *(part for layer in index.get(LEFT) or ()
                       for part in (layer['files'], layer['base']))):
            named.update(row[2] for row in rows.values() if row and row[2])
        for item in os.scandir(self.folder):
            if item.name not in named:
                try:
                    os.unlink(item.path)
                except OSError:
                    logger.debug('%s stays for now', item.path)

    # -- putting back ------------------------------------------------------- #

    def opened(self, *, waiting: bool, never_saved) -> None:
        """The case was just opened, and nothing has read a record yet.

        *waiting*: the work of a stopped session is offered back. Without an
        offer what is there stays, and is what the next close goes back to.
        """
        with self._lock:
            state = self._kept()
            if state is None:
                if (self.folder / INDEX).is_file():
                    shutil.rmtree(self.folder, ignore_errors=True)
                if not waiting and not never_saved():
                    self.keep()
                return
            self.other_mesh = state.get('mesh') != self._mesh()
            whole = True
            if (self.folder / UNFINISHED).is_file():
                whole = self._put_back(state)
                if (self.folder / UNFINISHED).is_file():
                    return                      # refused again: next time
            if waiting:
                self._set_aside(state)
            else:
                self.stands = whole
                self.drop_left()
                self.keep()

    def closed(self, *, declined: bool, changed: bool) -> None:
        """The case closes. *declined*: its changes are not to be saved;
        *changed*: settings are left unsaved, and nobody said so."""
        with self._lock:
            if declined:
                state = self._kept()
                if (state is not None and not self._put_back(state)
                        and not (self.folder / UNFINISHED).is_file()):
                    # The next open must not take what was declined for
                    # what a stopped session left.
                    shutil.rmtree(self.folder, ignore_errors=True)
            elif not changed and self._kept() is not None:
                self.keep()

    def _differing(self, state: dict) -> dict:
        """``{name: now}`` of the records that are not as *state* has them;
        now is None for one that is gone."""
        live, files = self._live(), state.get('files') or {}
        found = {name: live.get(name) for name in {*live, *files}
                 if (files.get(name) or [None, None])[:2]
                 != (live.get(name) or [None, None])}
        mesh = state.get('mesh') == self._mesh()
        if not mesh or any(_PUBLISHED.match(name) for name in found):
            # Another mesh is in the case than the one they were saved with.
            found = {name: row for name, row in found.items()
                     if _group(name) != 'workflow'}
        return found

    def _whole(self, row) -> bool:
        return bool(row and row[2]) and _signature(
            self.folder / row[2]) == row[:2]

    def _put_back(self, state: dict) -> bool:
        files = state.get('files') or {}
        found = self._differing(state)
        if not found:
            self._finished()
            return True
        back = [name for name in found if name in files]
        lost = [name for name in back if not self._whole(files[name])]
        if lost:
            logger.warning('the saved records are not put back, for %s is not '
                           'as it was kept', lost[0])
            self._finished()
            return False
        _write(self.folder / UNFINISHED, {'version': VERSION})
        try:
            # What the manifest names first, and the manifest last.
            for name in sorted(back, key=lambda name: (
                    name == MANIFEST, _is_record(name), name)):
                self._bring(files[name], name)
            for name in found:
                if name not in files and _is_record(name):
                    (self.root / name).unlink(missing_ok=True)
        except OSError:
            logger.warning('the saved records are put back at the next open',
                           exc_info=True)
            return False
        if state.get('mesh') == self._mesh():
            self._drop_new(name for name in found if name not in files)
        self._finished()
        return True

    def _bring(self, row, name: str) -> None:
        source, target = self.folder / row[2], self.root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_name(f'{target.name}.back.tmp')
        temporary.unlink(missing_ok=True)
        if _is_record(name):
            shutil.copy2(source, temporary)
        else:
            try:
                os.link(source, temporary)
            except OSError:
                shutil.copy2(source, temporary)
        replace_retrying(temporary, target)

    def _drop_new(self, names) -> None:
        """Files of a geometry the saved case does not have. One that is
        still being shown stays; nothing names it."""
        for name in names:
            path = self.root / name
            try:
                path.unlink(missing_ok=True)
                if path.parent != self.root / 'geometry':
                    path.parent.rmdir()
            except OSError:
                pass

    def _finished(self) -> None:
        try:
            (self.folder / UNFINISHED).unlink(missing_ok=True)
        except OSError:
            logger.warning('could not remove %s', UNFINISHED, exc_info=True)

    # -- the work of a stopped session -------------------------------------- #

    def _set_aside(self, state: dict) -> None:
        found = self._differing(state)
        if not found:
            return
        files, base, room = {}, {}, [COPIED_AT_MOST]
        for name, now in found.items():
            files[name] = None
            if now is not None:
                stored = self._store(self.root / name, _is_record(name), room)
                if stored is None:
                    logger.warning('%s is too large to set aside: the case '
                                   'stays as the stopped session left it', name)
                    self._sweep()
                    return
                files[name] = [*now, stored]
            base[name] = (state.get('files') or {}).get(name)
        index = self._index()
        index[LEFT] = [*(index.get(LEFT) or ()), {'files': files, 'base': base}]
        _write(self.folder / INDEX, index)
        self._put_back(state)

    def settled(self) -> None:
        """The program has written its own records of the case it just opened:
        that is no change a person made since."""
        with self._lock:
            index = self._index()
            seen, changed = set(), False
            for layer in reversed(index.get(LEFT) or ()):
                for name in layer['base']:
                    if name in seen or not _is_record(name):
                        continue
                    seen.add(name)
                    if not self._same(layer['base'][name], name):
                        now = _signature(self.root / name)
                        layer['base'][name] = now and [*now, self._store(
                            self.root / name, True, [0])]
                        changed = True
            if changed:
                _write(self.folder / INDEX, index)

    def _same(self, row, name: str) -> bool:
        """Whether the record in the case is still the one of *row*."""
        path = self.root / name
        now = _signature(path)
        if row is None or now is None:
            return row is None and now is None
        if now == row[:2]:
            return True
        return bool(row[2]) and now[0] == row[0] and filecmp.cmp(
            path, self.folder / row[2], shallow=False)

    def bring_back(self) -> list[str]:
        """The work set aside goes into the case again. What was changed
        since the case was opened stays; what was left out for it is
        answered (DP-8213)."""
        with self._lock:
            layers = self._index().get(LEFT) or []
            if not layers:
                return []
            files, base = {}, {}
            for layer in layers:
                files.update(layer['files'])
                base.update(layer['base'])
            later = {name for name in files if _is_record(name)
                     and not self._same(base[name], name)
                     and not self._same(files[name], name)}
            # What is known of a geometry goes with the manifest.
            stays = {_group(name) for name in later} - {'geometry'}
            whole = None
            if MANIFEST in later:
                # Bodies were added on both sides: each keeps its own.
                whole = merged(*(
                    _read(path) for path in (
                        self._stored(base[MANIFEST]),
                        self._stored(files[MANIFEST]), self.root / MANIFEST)))
            if stays:
                logger.warning('left out of the recovered work, for it was '
                               'changed since: %s', ', '.join(sorted(stays)))
            for name in sorted(files, key=lambda name: (
                    name == MANIFEST, _is_record(name), name)):
                row = files[name]
                if _group(name) in stays or (whole is not None and (
                        name in later or row is None)):
                    continue
                if row is None:
                    (self.root / name).unlink(missing_ok=True)
                elif self._whole(row):
                    self._bring(row, name)
                else:
                    logger.warning('%s of the recovered work is not whole', name)
            if whole:
                _write(self.root / MANIFEST, whole)
            return [_NAMES.get(name, name) for name in sorted(stays)]

    def _stored(self, row) -> Path:
        return self.folder / (row[2] if row and row[2] else 'nothing')

    def drop_left(self) -> None:
        """The offer is answered and saved, or refused."""
        with self._lock:
            index = self._index()
            if index.get(LEFT):
                index[LEFT] = []
                _write(self.folder / INDEX, index)
                self._sweep()


__all__ = ['OWN_RECORDS', 'SavedRecords', 'copy_model_records', 'merged',
           'what_it_says']
