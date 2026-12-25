#!/usr/bin/env python
# -*- coding: utf-8 -*-

import copy
import logging
import os
import re
import threading
from pathlib import Path

import yaml

from foammesh.support import own_writes
from foammesh.support.simple_db.simple_db import ConcurrentEditError, SimpleDB
from foammesh.support.simple_db.simple_schema import ValidationError
from foammesh.support.utils import replace_retrying

from .configurations_schema import (
    CONFIGURATIONS_VERSION_KEY,
    CURRENT_CONFIGURATIONS_VERSION,
    ID_REFERENCES,
    POSITION_ADDRESSED_LISTS,
    migrateDocument,
    schema,
)
from .file_db import (writeConfigurations, readBeside, readConfigurations,
                      readSavedSeq, FileGroup, newFiles)

logger = logging.getLogger(__name__)


FILE_NAME = 'configurations.h5'
DB_KEY = 'configurations'

#: Why each configuration version was retired, keyed by the version that could
#: no longer be opened.  A bare "unsupported version" told the user nothing
#: about what to do next.
_VERSION_NOTES = {
    13: ('the SALOME hybrid meshing pipeline was removed and replaced by Gmsh; '
         'projects saved on it have no engine to open with'),
}


class ConfigurationVersionError(ValueError):
    """A project file was written by an incompatible FoamMesh version."""

    def __init__(self, found: int, expected: int):
        self.found = found
        self.expected = expected
        reason = _VERSION_NOTES.get(found)
        message = (f'this project uses FoamMesh configuration version {found}, '
                   f'but this build reads version {expected}')
        if reason:
            message += f'. Version {found} was retired because {reason}'
        message += ('. Re-import the geometry into a new project to continue.'
                    if found < expected else
                    '. Upgrade FoamMesh to open it.')
        super().__init__(message)


class ConfigurationReadError(ValidationError):
    """DP-6475. A project file holds a value this build cannot read.

    The validator's own error names a field path and a clause ("must be a
    number"), which is not a sentence a person can act on, and ``str()`` of it
    was the clause alone -- what the local API's open answered. This one is
    the whole sentence: the case folder, the field path and what is wrong
    with it. It is still a ``ValidationError`` (and so a ``ValueError``), so
    every caller that refused one goes on refusing this.
    """

    def __init__(self, configFile, error: ValidationError):
        super().__init__(error.type, error.message, error.name, error.path)
        configFile = Path(configFile)
        storage = configFile.parent
        self.casePath = storage.parent if storage.name == 'foammesh' else storage
        self.configFile = configFile
        where = (error.path or '').strip('/') or error.name or ''
        self.fieldPath = where
        self.sentence = (
            f'The case in {self.casePath} cannot be opened: its project file '
            f'({configFile.name}) holds a value FoamMesh cannot read. The value '
            f'at "{where}" {error.message}. Restore the case from a copy, or '
            f're-import the geometry into a new case.')

    def toMessage(self):
        return self.sentence

    def __str__(self):
        return self.sentence


class _SurfaceKeys:
    """Hands out the keys surfaces are stored under in one database.

    DP-7235. It was one number for the whole process, and opening a second
    case set it back, so the first case's next import could overwrite one of
    its own surfaces. It belongs to a database and is shared with its working
    copies: two copies open at once must not both take the same key.
    """

    def __init__(self):
        self._last = 0

    def next(self, taken):
        while True:
            self._last += 1
            key = f'Geometry{self._last}'
            if key not in taken:
                return key

    def passOver(self, keys):
        """Never hand out one of *keys*, which arrived from elsewhere."""
        for key in keys:
            number = re.search(r'(\d+)$', str(key))
            if number:
                self._last = max(self._last, int(number.group(1)))


#: DP-8987. Where the window stands in the workflow. The case keeps it, so it
#: opens where it was saved, but going to another step changes nothing.
PLACE = 'step'


def onlyThePlace(before, after) -> bool:
    """Whether two documents differ in nothing but :data:`PLACE`."""
    return (isinstance(before, dict) and isinstance(after, dict)
            and before.get(PLACE) != after.get(PLACE)
            and {**before, PLACE: None} == {**after, PLACE: None})


class HeldState:
    """The document and its surfaces as they stood at one moment (DP-7232)."""

    __slots__ = ('document', 'files', 'savedSeq', 'revision', 'beside',
                 'places')

    def __init__(self, document, files, savedSeq, revision, beside=None,
                 places=0):
        self.document = document
        self.files = files
        self.savedSeq = savedSeq
        self.revision = revision
        self.beside = beside
        self.places = places


def _surfaceRows(content, base):
    """The geometry rows in a copy taken of *base*, or none it can see."""
    if base == 'geometry':
        rows = content
    elif base:
        rows = None
    else:
        rows = (content or {}).get('geometry')
    return rows if isinstance(rows, dict) else {}


def _caseOf(path):
    """The case whose settings are kept in *path* (`<case>/foammesh`)."""
    path = Path(path)
    return path.parent if path.name == 'foammesh' else path


class Configurations(SimpleDB):
    def __init__(self, schema):
        super().__init__(schema)

        self._path = None
        #: DP-8967. The case it is of, in a copy or a view of it too.
        self.caseFolder = None
        self._files = newFiles()
        #: DP-7234. The surfaces this copy was handed, so a commit writes back
        #: only those it added, replaced or removed.
        self._filesBaseline = newFiles()
        self._surfaceKeys = _SurfaceKeys()
        #: DP-7232. Held while a change lands and while the state to write is
        #: taken, so a save in another thread never sees half a change.
        self._changeLock = threading.RLock()

        self._defaults = None

        #: Plan 35 CR9. ``seq`` of the last change set the file on disk holds,
        #: and the project's autosave journal once a session attaches one.
        self.savedSeq = 0
        self.autosave = None
        #: DP-8139. Reads the record kept beside the settings, for a save to
        #: write with them, and what the file just loaded held of it.
        self.readBeside = None
        self.loadedBeside = None
        #: DP-8156. Keeps the records of the open case as they were saved.
        self.savedRecords = None
        #: DP-5712. Sentences the load migration left for the Console.
        self.loadNotes = []
        #: DP-8987. How many of the revisions only moved :data:`PLACE`, and
        #: how many of those the file on disk holds.
        self._places = self._placesSaved = 0

    def create(self, path):
        self._refuseIfView('create')
        self._path = path / FILE_NAME
        self.caseFolder = _caseOf(path)
        self.createData()
        # DP-8139. A new case has no record, and its file says so.
        read, self.readBeside = self.readBeside, dict
        try:
            self._save()
        finally:
            self.readBeside = read

    def load(self, path):
        self._refuseIfView('load')
        self._path = path / FILE_NAME
        self.caseFolder = _caseOf(path)
        data, files, _maxIds = readConfigurations(self._path)
        document = yaml.full_load(data)
        version = int(document.get(CONFIGURATIONS_VERSION_KEY, 0))
        if version != CURRENT_CONFIGURATIONS_VERSION:
            raise ConfigurationVersionError(version, CURRENT_CONFIGURATIONS_VERSION)
        # Fill absent leaves from the schema instead of refusing the file: a
        # field added within the same configuration version must not make an
        # existing project unopenable. Values that are present are still
        # validated, so out-of-range or wrong-enum data is rejected as before.
        # A *renamed* field has to be rewritten before that, because
        # validation keeps only the keys the schema names and would otherwise
        # throw the old spelling away and substitute a default.
        # DP-5712. What the migration had to read differently, for the
        # window to print in the Console once the project is open.
        notes = []
        try:
            content = self.validateData(
                migrateDocument(document, notes), fillWithDefault=True)
        except ValidationError as error:
            # DP-6475. Said in a sentence that names the case and the field.
            raise ConfigurationReadError(self._path, error) from error
        with self._changeLock:
            self._lastRows = self._rowNumbers()
            self._content = content
            self._revision += 1
            self.loadNotes = notes
            self._files = files
            self._surfaceKeys.passOver(files[FileGroup.GEOMETRY_POLY_DATA.value])
            self.savedSeq = readSavedSeq(self._path)
            self.loadedBeside = readBeside(self._path)

    def readError(self):
        """Why this document could not be opened again, or None.

        DP-6988. The check :meth:`load` makes, asked before a copy of the
        case is written rather than after it.
        """
        try:
            self.validateData(self._content, fillWithDefault=True)
        except ValidationError as error:
            return ConfigurationReadError(self._path or Path(FILE_NAME), error)
        return None

    def save(self):
        self._refuseIfView('save')
        # A change set that left the document as it was still has a seq the
        # file must cover, or it would be offered back after a crash.
        # DP-7231. One of this session's, that is: the records waiting for an
        # answer in the recovery offer are nothing to save.
        autosave = self._ownAutosave()
        if (self.isModified() or self._places != self._placesSaved
                or (autosave is not None and autosave.unsaved)):
            self._save()
        else:
            self.keepRecords()

    def saveAs(self, path):
        self._refuseIfView('saveAs')
        self._path = path / FILE_NAME
        self.caseFolder = _caseOf(path)
        self._save()

    def besideChanged(self):
        """DP-8171. What is saved beside the settings changed and no setting
        did: whose the point of a region is. The case is unsaved."""
        self._refuseIfView('besideChanged')
        with self._changeLock:
            self._modified = True
            self._revision += 1

    def changing(self):
        """Hold the document still, or change it as one step.

        DP-7232. ``with db.changing():`` around several changes that belong
        together, or around reading several things that must agree. It is held
        for moments only: never write a file inside it.
        """
        return self._changeLock

    def heldState(self):
        """The state as it stands now, for a writer to take its time over."""
        with self._changeLock:
            return HeldState(
                copy.deepcopy(self._content),
                {group: dict(entries) for group, entries in self._files.items()},
                self.savedSeq, self._revision,
                self.readBeside() if self.readBeside is not None else None,
                self._places)

    def writeCopy(self, path, held):
        """Write *held* as the project file in the folder *path*.

        DP-7232. Unlike :meth:`saveAs` it leaves this database alone: where it
        is saved and whether it has unsaved changes stay as they are, so an
        edit or a save that lands meanwhile is not lost.
        """
        self._writeStore(Path(path) / FILE_NAME, held, held.savedSeq)

    def addGeometryPolyData(self, pd):
        self._refuseIfView('addGeometryPolyData')
        key = self._surfaceKeys.next(self._files['geometry'])

        self._files['geometry'][key] = pd
        self._modified = True

        return key

    def removeGeometryPolyData(self, key):
        self._refuseIfView('removeGeometryPolyData')
        # Plan 37 UF20. A primitive's surfaces have no file (``path`` is
        # None); removing one used to store a ``None`` key beside the string
        # ones, and every later sort of the store -- the copy an unlock keeps
        # for its undo -- failed with "'<' not supported between NoneType
        # and str".
        if key is None:
            return
        self._files['geometry'][key] = None
        self._modified = True

    def geometryPolyData(self, key):
        return self._files['geometry'][key]

    def updateGeometryPolyData(self, key, pd):
        self._refuseIfView('updateGeometryPolyData')
        self._files['geometry'][key] = pd
        self._modified = True

    def checkout(self, path: str = ''):
        """Clone the data *and* the file store.

        ``SimpleDB.checkout`` copies only the document, so a working copy used
        to start with no files at all: ``checkout().geometryPolyData(key)``
        raised ``KeyError`` for every surface that already existed. That is the
        read the 3D scene makes for each imported geometry, so nothing an
        import produced could ever be drawn, and the domain bounds derived from
        those actors stayed unknown. The copy is shallow on purpose -- the VTK
        objects are shared, and :meth:`commit` merges the mapping back.
        """
        with self._changeLock:
            working = super().checkout(path)
            working.caseFolder = self.caseFolder
            for group, entries in self._files.items():
                working._files.setdefault(group, {}).update(entries)
                working._filesBaseline.setdefault(group, {}).update(entries)
        return working

    def changedFiles(self):
        """The surfaces this copy added, replaced or removed, by group.

        DP-7234. A checkout shares the VTK objects and an edit replaces one
        rather than changing it, so a surface that is still the object it was
        handed has not been touched. A removed one is ``None``.
        """
        changed = {}
        for group, entries in self._files.items():
            handed = self._filesBaseline.get(group, {})
            changed[group] = {
                key: value for key, value in entries.items()
                if key not in handed or handed[key] is not value}
        return changed

    def isChanged(self) -> bool:
        return super().isChanged() or any(self.changedFiles().values())

    def restore(self, snapshot):
        with self._changeLock:
            before, modified = self._content, self._modified
            super().restore(snapshot)
            self._notePlace(before, modified)
            # DP-7235. Surfaces a crash recovery put in the store.
            self._surfaceKeys.passOver(self._files['geometry'])

    def view(self, path: str = ''):
        """A read-only look at the document *and* the file store, uncopied.

        Plan 50 IP11 (DP-6341). The store is shared, not merged into a fresh
        mapping: ``view().geometryPolyData(key)`` answers the very VTK object
        the database holds, and every store write refuses the way the
        document writes do (``SimpleDB.view``).
        """
        viewed = super().view(path)
        viewed._files = self._files
        viewed.caseFolder = self.caseFolder
        return viewed

    def idReferences(self):
        """The project schema's own map of where list keys are quoted.

        See ``ID_REFERENCES``. The merge reads this when it has to renumber an
        element two working copies both added at the same key.
        """
        return ID_REFERENCES

    def positionAddressedLists(self):
        """The project schema's lists that are indexed rather than keyed.

        See ``POSITION_ADDRESSED_LISTS``. The merge reads this to know which
        collections it must not renumber, because moving an element of one
        changes what every index into it means.
        """
        return POSITION_ADDRESSED_LISTS

    def commit(self, data):
        # Plan 50 IP11 (DP-6341). Refused before the file store is touched.
        self._refuseIfView('commit into a view')
        if data.isReadOnly():
            super().commit(data)            # raises ReadOnlyViewError
        with self._changeLock:
            return self._commit(data)

    def _filesToApply(self, data):
        """What committing *data* does to the surface store.

        DP-7234. The copy's own changes only: every commit used to write back
        the whole store as it was when the copy was taken, which put an old
        shape back over a repair or a move made since. A surface both sides
        changed is refused, as a field both changed is; one that either side
        removed from the project stays removed.
        """
        if not data._modified or not data._editable:
            return {}
        base = (data._base[len(self._base) + 1:] if self._base
                else data._base)
        before = _surfaceRows(data._baseline, base)
        mine = _surfaceRows(data._content, base)
        here = _surfaceRows(self._content, self._base)
        changes, conflicts = {}, []
        for group, entries in data.changedFiles().items():
            handed = data._filesBaseline.get(group, {})
            store = self._files.get(group, {})
            changes[group] = {}
            for key, value in entries.items():
                now = store.get(key)
                if now is not handed.get(key) and now is not value:
                    row = next((row for row, surface in before.items()
                                if surface.get('path') == key), None)
                    if row is not None and row not in here:
                        continue
                    if row is None or row in mine:
                        conflicts.append(f'geometry/{key if row is None else row}/path')
                        continue
                changes[group][key] = value
        if conflicts:
            raise ConcurrentEditError(sorted(conflicts))
        return changes

    def movesOnlyThePlace(self) -> bool:
        """DP-8999. Whether all that this working copy changes is the place
        in the workflow."""
        return (onlyThePlace(self._baseline, self._content)
                and not any(self.changedFiles().values()))

    def _notePlace(self, before, modified):
        """DP-8987. A change from *before* that only moved the place in the
        workflow leaves the case as saved as it was."""
        if onlyThePlace(before, self._content):
            self._modified = modified
            self._places += 1

    def _commit(self, data):
        files = self._filesToApply(data)
        moves = (data._modified and data._editable
                 and data._base == self._base
                 and isinstance(data._baseline, dict)
                 and data._baseline.get(PLACE) != data._content.get(PLACE)
                 and not any(files.values()))
        before, modified = self.snapshot() if moves else None, self._modified

        from .surface_intent import assess_before_rename, unassessed_names
        names_before = unassessed_names(self._content)
        remap = super().commit(data)
        # DP-7234. Only once the document took the commit: one it refused
        # must leave the surfaces as they were too.
        for group, entries in files.items():
            self._files.setdefault(group, {}).update(entries)
        # Plan 49 SR7 (DP-5788). A surface renamed before anyone assessed it
        # keeps the purpose its old name gave it.
        assess_before_rename(self._content, names_before)
        # Plan 49 (DP-6050). A surface this commit added is assessed now, as
        # opening the project would assess it, so the run and export gates
        # and the hand-off read the same roles before and after a reopen.
        if unassessed_names(self._content):
            from .surface_intent import migrate_surface_intent
            migrate_surface_intent(self._content)
        # Plan 49 SR1. A deleted, replaced or renamed surface reaches every
        # relation naming it in the same change, so the relation is marked
        # unresolved (or follows the rename) in the snapshot undo restores.
        # Reads only, unless the project holds surface intent.
        # Plan 49 SR3. A periodic pair edited on the Geometry or the Gmsh
        # Periodic page reaches its relation in the same change.
        from .surface_intent import (refresh_surface_intent,
                                     sync_periodic_relations)
        sync_periodic_relations(self._content)
        refresh_surface_intent(self._content)
        if moves:
            self._notePlace(before, modified)
        return remap

    def _newDB(self, schema, editable=False):
        db = Configurations(schema)
        db._editable = editable
        db._surfaceKeys = self._surfaceKeys

        return db

    def _ownAutosave(self):
        """The autosave journal of the project this db is saved into, if any."""
        autosave = self.autosave
        if autosave is None or self._path is None:
            return None
        try:
            if Path(self._path).resolve().parent != autosave.directory:
                return None  # a copy saved elsewhere does not settle our journal
        except OSError:
            return None
        return autosave

    def keepRecords(self, step='keep') -> bool:
        """DP-8156. The geometry, the finished steps and the other records of
        the case are kept as they are at this save. The settings are saved
        all the same when they cannot be."""
        records = self.savedRecords
        if records is None or not records.of(self._path):
            return False
        try:
            getattr(records, step)()
            return True
        except Exception:  # noqa: BLE001 - never fail the save itself
            logger.warning('the records of this save are not kept',
                           exc_info=True)
            return False

    def _save(self):
        """Replace the configuration store only after a complete new file exists.

        A partially written HDF5 file makes an in-place OpenFOAM case impossible
        to reopen.  Keeping the previous file until ``os.replace`` succeeds is
        the minimum recovery guarantee for all FoamMesh-owned case state.

        Plan 35 CR9 save order: take ``seq`` = N *before* serialising (so the
        content holds at least everything through N), write the temporary,
        fsync, replace, fsync the directory, and only then tell the journal it
        may compact through N. A crash anywhere before the replace leaves the
        old file and its old ``saved_seq``; the journal still covers the rest.
        """
        autosave = self._ownAutosave()
        # Before the state is held, not inside: it may write the offer's file.
        savedSeq = autosave.seq_to_save() if autosave is not None else self.savedSeq
        held = self.heldState()
        prepared = self.keepRecords('prepare')
        self._writeStore(self._path, held, savedSeq)
        if prepared:
            self.keepRecords('commit')
        with self._changeLock:
            # DP-7232. A change that landed while the file was written is not
            # in it, so it is still unsaved.
            if self._revision - self._places == held.revision - held.places:
                self._modified = False
            self._placesSaved = held.places
        if autosave is not None:
            self.savedSeq = savedSeq
            autosave.saved(savedSeq)

    @staticmethod
    def _writeStore(target, held, savedSeq):
        from foammesh.core.project.journal import fault_point, fsync_directory
        temporary = target.with_suffix(f'{target.suffix}.tmp')
        try:
            # DP-8505. libyaml's writer: the same document. The one in Python
            # held the window 0.9 s for a part of 900 faces, at every save.
            text = yaml.dump(held.document,
                             Dumper=getattr(yaml, 'CDumper', yaml.Dumper))
            writeConfigurations(temporary, text, held.files, savedSeq,
                                held.beside)
            fault_point('save-temp-written', file=FILE_NAME)
            # Windows only permits fsync on a writable descriptor.
            with temporary.open('r+b') as saved:
                os.fsync(saved.fileno())
            fault_point('save-temp-fsynced', file=FILE_NAME)
            replace_retrying(temporary, target)
            own_writes.record(target)
            fault_point('save-replaced', file=FILE_NAME)
        finally:
            if temporary.exists():
                temporary.unlink()
        try:
            fsync_directory(target.parent)
        except OSError:
            pass
        fault_point('save-dir-fsynced', file=FILE_NAME)


defaultsDB = Configurations(schema)
defaultsDB.createData()
