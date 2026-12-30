#!/usr/bin/env python
# -*- coding: utf-8 -*-

import logging
import shutil
import uuid
from pathlib import Path

from PySide6.QtCore import QObject

from foammesh.settings.local_settings import (
    LocalSettings, carryLegacyCoreCount,
)
from foammesh.db.configurations import (
    FILE_NAME as CONFIGURATIONS_FILE, Configurations)
from foammesh.db.configurations_schema import schema
from foammesh.support import own_writes
from foammesh.core.project import Event, ProjectState, history_files
from foammesh.core.case.conflict import CaseConflictError, CaseExternalSnapshot
from foammesh.core.case.model import CaseMetadata, save_case_metadata
from foammesh.core.case.artifact_history import ArtifactHistoryStore
from foammesh.core.case.moved_case import settle
from foammesh.core.project.saved_records import copy_model_records
from foammesh.support.utils import replace_retrying

logger = logging.getLogger(__name__)

# Transaction history is persisted alongside the configuration so the audit
# trail survives reopening the project. It is non-critical: a missing or corrupt
# file degrades to "no prior history", never blocks opening the project.
HISTORY_FILE = history_files.HISTORY_FILE
PROPOSALS_FILE = history_files.PROPOSALS_FILE


#: DP-7517. What the programs of a run write, as ``CaseExternalSnapshot`` names it.
WRITTEN_BY_RUNS = ('constant/polyMesh', 'constant/triSurface')


class StateSaveCancelled(Exception):
    """Save as was cancelled before the copy was complete; nothing was made."""


class Project(QObject):
    def __init__(self, path, *, storage_path=None, event_bus=None):
        super().__init__()

        self._path = Path(path).resolve()
        self._storagePath = Path(storage_path).resolve() if storage_path else self._path
        self._storagePath.mkdir(parents=True, exist_ok=True)
        self._settings = LocalSettings(self._storagePath)
        self._lock = None
        self._db = Configurations(schema)
        self._state = None
        self._eventBus = event_bus
        #: DP-7305. How often the mesh changed, and how many of those changes
        #: a save has covered.
        self._artifactChanges = 0
        self._artifactChangesSaved = 0
        self._externalBaseline = None
        #: DP-7517. What another program changed, kept until the person has
        #: answered; and how many commands of this case run now.
        self._outsideChanges = ()
        self._commandsRunning = 0

    @property
    def path(self):
        return self._path

    @property
    def storagePath(self):
        """Directory owned by FoamMesh for configuration and audit data.

        Authored project directories use the project root. In-place cases use their
        ``foammesh/`` sidecar so native OpenFOAM files stay separate.
        """
        return self._storagePath

    @property
    def isInPlace(self):
        """Whether this project stores FoamMesh data in a case sidecar."""
        return self._storagePath != self._path

    def name(self):
        """The case's name: DP-8183, that of its project file, when it has
        one; its working folder has only the first letters."""
        from foammesh.core.case.project_files import case_name
        return case_name(self.path)

    def db(self):
        return self._db

    def state(self):
        """The project-state engine wrapping this project's configuration.
        All edits (GUI/API/CLI) should commit through this object so they
        become recorded, undoable transactions.
        """
        if self._state is None:
            self._state = ProjectState(self._db, bus=self._eventBus)
        return self._state

    @property
    def isDirty(self):
        return (self._db.isModified()
                or self._artifactChanges != self._artifactChangesSaved)

    def assertUnchanged(self):
        if self._externalBaseline is None:
            return
        current = CaseExternalSnapshot.capture(self._path, self._storagePath)
        changed = self._notOurs(current)
        if self._commandsRunning:
            # A run writes the mesh and the surfaces now; what was changed
            # in them before it began is kept already.
            changed = tuple(name for name in changed if name not in WRITTEN_BY_RUNS)
        changed = tuple(sorted({*self._outsideChanges, *changed}))
        if changed:
            raise CaseConflictError(changed)

    def acceptExternalChanges(self):
        """Take the case on disk as the one that is open: it was just opened,
        or just written whole. What was changed outside is answered."""
        self._outsideChanges = ()
        self._externalBaseline = CaseExternalSnapshot.capture(self._path, self._storagePath)

    # -- DP-7517: a command of this case, from before to after -------------- #

    def outsideChanges(self) -> tuple:
        """What another program changed and nobody has answered yet."""
        return self._outsideChanges

    def commandBegan(self) -> bool:
        """A command starts; whether it is the only one running. The files
        are then looked at (:meth:`noteOutsideChanges`) before it writes."""
        self._commandsRunning += 1
        return self._commandsRunning == 1

    def commandRunning(self) -> bool:
        return self._commandsRunning > 0

    def commandEnded(self) -> None:
        self._commandsRunning -= 1

    def noteOutsideChanges(self) -> None:
        """Keep what differs before a command writes: nobody here did that."""
        current = self._lookAtFiles()
        if current is not None and self._externalBaseline is not None:
            self._keepOutsideChanges(self._notOurs(current))

    def acceptOwnWrites(self) -> None:
        """The files as the command left them are FoamMesh's own.

        The settings file has one writer here, so one that changed while the
        command ran and was not written by it is an outside change as well.
        """
        current = self._lookAtFiles()
        if current is None:
            return
        if self._externalBaseline is not None:
            self._keepOutsideChanges(
                name for name in self._notOurs(current)
                if Path(name).name == CONFIGURATIONS_FILE)
        self._externalBaseline = current

    def _lookAtFiles(self):
        """The files as they are; None when one cannot be read now. A command
        does not fail for that: the files are compared at the next one."""
        try:
            return CaseExternalSnapshot.capture(self._path, self._storagePath)
        except OSError:
            logger.warning('could not look for outside changes of the case',
                           exc_info=True)
            return None

    def _notOurs(self, current) -> tuple:
        return tuple(name for name in self._externalBaseline.differences(current)
                     if not own_writes.is_own(self._path / name))

    def _keepOutsideChanges(self, names) -> None:
        self._outsideChanges = tuple(
            sorted(set(self._outsideChanges) | set(names)))

    def markArtifactChanged(self):
        self._artifactChanges += 1
        self.acceptOwnWrites()
        self.state().bus.publish(
            Event.ARTIFACT_MESH_CHANGED, case_id=str(self._path), path=str(self._path))
        self.state().bus.publish(
            Event.ARTIFACT_STALE, case_id=str(self._path),
            artifact_ids=('quality', 'exports'), reason='mesh fingerprint changed')

    def markGeometryChanged(self):
        """Publish geometry invalidation after an already-recorded state edit."""
        self.state().bus.publish(
            Event.ARTIFACT_GEOMETRY_CHANGED, case_id=str(self._path), path=str(self._path))

    def unifiedHistory(self):
        """Merge undoable state edits with non-undoable artifact operations."""
        state_entries = []
        for item in self.state().dump_history():
            value = dict(item)
            value['kind'] = 'state'
            state_entries.append(value)
        artifact_entries = [item.to_dict() for item in ArtifactHistoryStore(self._path).entries()]
        return sorted(
            (*state_entries, *artifact_entries),
            key=lambda item: (item.get('timestamp', ''), item.get('tx_id', item.get('entry_id', ''))))

    def getLocalSetting(self, key):
        return self._settings.get(key)

    def setLocalSetting(self, key, value):
        self._settings.set(key, value)

    def save(self):
        self.assertUnchanged()
        covered = self._artifactChanges
        self._db.save()
        self._saveHistory(self._storagePath)
        # DP-7305. A mesh change that landed while this was written is not
        # covered by it, so the case is still unsaved.
        self._artifactChangesSaved = covered
        self.acceptExternalChanges()
        self.state().bus.publish(
            Event.PROJECT_SAVED, case_id=str(self._path), path=str(self._path))

    def keepRecords(self):
        """The finished steps and the geometry are saved, with settings that
        are saved already (DP-8156)."""
        if not self._db.isModified():
            self._db.keepRecords()

    def saveAs(self, path, *, storage_path=None):
        path = Path(path)
        path.mkdir()
        destination = Path(storage_path) if storage_path else path
        destination.mkdir(parents=True, exist_ok=True)
        self._db.saveAs(destination)
        self._settings.saveAs(destination)
        self._saveHistory(destination)

    def saveStateCopy(self, case_path):
        """Write the current in-memory FoamMesh state into an existing case copy."""
        case = Path(case_path)
        destination = case / 'foammesh' if self.isInPlace else case
        destination.mkdir(parents=True, exist_ok=True)
        state, history = self._heldState()
        self._db.writeCopy(destination, state)
        self._settings.writeCopy(destination)
        self._writeHistory(destination, *history)

    def _heldState(self):
        """The configuration and its history as they stand at this moment.

        DP-7232. A copy is written from these, in a worker thread, while the
        case stays open. It used to be written by pointing the open case at
        the copy and back again, so an edit or a save that landed meanwhile
        was lost from the case it was made in.
        """
        with self.state().changing():
            return self._db.heldState(), (self.state().dump_history(),
                                          self.state().dump_proposals())

    def saveStateAsCase(self, case_path, cancelled=None):
        """Atomically create a case of settings and geometry; no mesh is copied.

        ``cancelled`` is polled between the writes, from the worker thread
        this runs in (Plan 39 VI1, F6b). When it answers true the staging copy
        is removed and :class:`StateSaveCancelled` is raised, so the destination
        is never half made: it either appears whole or not at all.
        """
        def checkpoint():
            if cancelled is not None and cancelled():
                raise StateSaveCancelled(str(case_path))

        destination = Path(case_path).resolve()
        if destination.exists():
            raise FileExistsError(f'destination already exists: {destination}')
        staging = destination.with_name(
            f'.{destination.name}.foammesh-state-{uuid.uuid4().hex}')
        try:
            sidecar = staging / 'foammesh'
            sidecar.mkdir(parents=True)
            checkpoint()
            state, history = self._heldState()
            self._db.writeCopy(sidecar, state)
            checkpoint()
            self._settings.writeCopy(sidecar)
            self._writeHistory(sidecar, *history)
            self._copySizingProposals(staging)
            checkpoint()
            self._copyGeometry(staging, checkpoint)
            copy_model_records(self._path, staging)
            # DP-9539. The records of the geometry name the case they are in.
            settle(staging, destination, roots=(self._path,))
            save_case_metadata(staging, CaseMetadata(provenance={
                'state_saved_from': str(self._path),
                'state_saved_from_name': self.name(),        # DP-9224
                'copy_policy': 'foammesh-state-only-no-native-artifacts',
            }))
            checkpoint()
            replace_retrying(staging, destination)
        except Exception:
            shutil.rmtree(staging, ignore_errors=True)
            raise
        return destination

    def _copyGeometry(self, case_path, checkpoint):
        """DP-9426. Carry the imported geometry into the copy.

        The settings name it, and the copy showed it in the tree with its
        step locked while Preparation found none to prepare.
        """
        held = Path(self._path) / 'foammesh' / 'geometry'
        if not held.is_dir():
            return

        def copy(source, target):
            checkpoint()
            return shutil.copy2(source, target)

        shutil.copytree(held, Path(case_path) / 'foammesh' / 'geometry',
                        copy_function=copy, dirs_exist_ok=True)

    def _copySizingProposals(self, case_path):
        """DP-6705. Carry ``foammesh/sizing/proposals.json`` into the copy.

        It is FoamMesh state, not a native artifact: it says which values
        FoamMesh's sizing proposed and which a FoamCAD model filled (the
        ``*`` beside them), and the size each filled level is counted from
        again when the base grid changes. Without it the copy lost every
        mark, and its filled levels stopped following the base grid.
        """
        from foammesh.core.sizing.proposals import proposals_path

        source = proposals_path(self._path)
        if not source.is_file():
            return
        target = proposals_path(case_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)

    def new(self):
        self._settings.acquireLock(0.01)
        self._db.create(self._storagePath)
        self.acceptExternalChanges()

    def open(self, create=False):
        self._settings.acquireLock(0.01)
        self._db.load(self._storagePath)
        # DP-691. Meshing resources is the only core-count input; an old
        # case's Parallel Environment count is carried onto it once.
        try:
            carryLegacyCoreCount(self._storagePath, self._db)
        except Exception:  # noqa: BLE001 - never block opening a case
            logger.warning('could not carry the legacy core count',
                           exc_info=True)
        self._loadHistory(self._storagePath)
        self.acceptExternalChanges()

    def _saveHistory(self, path):
        self._writeHistory(path, self.state().dump_history(),
                           self.state().dump_proposals())

    def _writeHistory(self, path, history, proposals):
        try:
            self._atomicWriteJson(path / HISTORY_FILE, history)
            self._atomicWriteJson(path / PROPOSALS_FILE, proposals)
        except OSError:
            logger.warning('could not write transaction history', exc_info=True)

    @staticmethod
    def _atomicWriteJson(path, value):
        """Write a FoamMesh-owned JSON document without truncating its prior value."""
        history_files.write_json(path, value)

    def _loadHistory(self, path):
        history_files.load_history(path, self.state())

    def autosave(self):
        """Plan 35 CR9. This project's autosave journal, once a session attached it."""
        return getattr(self._db, 'autosave', None)

    def close(self, *, declined=False):
        """*declined* (DP-8156): the person closes without saving, so the
        geometry and the finished steps go back with the settings."""
        # An orderly close: unsaved change sets were saved or declined, so the
        # journal drops them. An unanswered recovery offer is kept.
        autosave = self.autosave()
        if autosave is not None:
            try:
                autosave.close(discard=True)
            except Exception:  # noqa: BLE001 - closing must not fail on the journal
                logger.warning('could not close the autosave journal', exc_info=True)
        records = getattr(self._db, 'savedRecords', None)
        if records is not None:
            try:
                records.closed(declined=declined, changed=self._db.isModified())
            except Exception:  # noqa: BLE001 - the case closes with what is there
                logger.warning('the saved records could not be used', exc_info=True)
        self._settings.releaseLock()
        self._externalBaseline = None
