#!/usr/bin/env python
# -*- coding: utf-8 -*-

import os
from pathlib import Path

import yaml

from foammesh.support.simple_db.simple_db import SimpleDB
from foammesh.support.simple_db.simple_schema import ValidationError

from .configurations_schema import (
    CONFIGURATIONS_VERSION_KEY,
    CURRENT_CONFIGURATIONS_VERSION,
    ID_REFERENCES,
    POSITION_ADDRESSED_LISTS,
    migrateDocument,
    schema,
)
from .file_db import (writeConfigurations, readConfigurations, readSavedSeq,
                      FileGroup, newFiles)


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


class Configurations(SimpleDB):
    _geometryNextKey = 0

    def __init__(self, schema):
        super().__init__(schema)

        self._path = None
        self._files = newFiles()

        self._defaults = None

        #: Plan 35 CR9. ``seq`` of the last change set the file on disk holds,
        #: and the project's autosave journal once a session attaches one.
        self.savedSeq = 0
        self.autosave = None
        #: DP-5712. Sentences the load migration left for the Console.
        self.loadNotes = []

    def create(self, path):
        self._refuseIfView('create')
        self._path = path / FILE_NAME
        self.createData()
        self._save()

    def load(self, path):
        self._refuseIfView('load')
        self._path = path / FILE_NAME
        data, files, maxIds = readConfigurations(self._path)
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
        self._content = content
        self.loadNotes = notes
        self._files = files
        Configurations._geometryNextKey = maxIds[FileGroup.GEOMETRY_POLY_DATA.value]
        self.savedSeq = readSavedSeq(self._path)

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
        autosave = self._ownAutosave()
        if self.isModified() or (
                autosave is not None and autosave.applied_seq > self.savedSeq):
            self._save()

    def saveAs(self, path):
        self._refuseIfView('saveAs')
        self._path = path / FILE_NAME
        self._save()

    def addGeometryPolyData(self, pd):
        self._refuseIfView('addGeometryPolyData')
        Configurations._geometryNextKey += 1
        key = f'Geometry{Configurations._geometryNextKey}'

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
        working = super().checkout(path)
        for group, entries in self._files.items():
            working._files.setdefault(group, {}).update(entries)
        return working

    def view(self, path: str = ''):
        """A read-only look at the document *and* the file store, uncopied.

        Plan 50 IP11 (DP-6341). The store is shared, not merged into a fresh
        mapping: ``view().geometryPolyData(key)`` answers the very VTK object
        the database holds, and every store write refuses the way the
        document writes do (``SimpleDB.view``).
        """
        viewed = super().view(path)
        viewed._files = self._files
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
        for key in data._files:
            self._files[key].update(data._files[key])

        from .surface_intent import assess_before_rename, unassessed_names
        names_before = unassessed_names(self._content)
        remap = super().commit(data)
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
        return remap

    def _newDB(self, schema, editable=False):
        db = Configurations(schema)
        db._editable = editable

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
        from foammesh.core.project.journal import fault_point, fsync_directory
        autosave = self._ownAutosave()
        savedSeq = autosave.applied_seq if autosave is not None else self.savedSeq
        temporary = self._path.with_suffix(f'{self._path.suffix}.tmp')
        try:
            writeConfigurations(temporary, self.toYaml(), self._files, savedSeq)
            fault_point('save-temp-written', file=FILE_NAME)
            # Windows only permits fsync on a writable descriptor.
            with temporary.open('r+b') as saved:
                os.fsync(saved.fileno())
            fault_point('save-temp-fsynced', file=FILE_NAME)
            os.replace(temporary, self._path)
            fault_point('save-replaced', file=FILE_NAME)
        finally:
            if temporary.exists():
                temporary.unlink()
        try:
            fsync_directory(self._path.parent)
        except OSError:
            pass
        fault_point('save-dir-fsynced', file=FILE_NAME)
        self._modified = False
        if autosave is not None:
            self.savedSeq = savedSeq
            autosave.saved(savedSeq)


defaultsDB = Configurations(schema)
defaultsDB.createData()
