"""Persistent case-session owner used by headless and future desktop adapters."""
from __future__ import annotations

import asyncio
import ctypes
import json
import logging
import os
import socket
import sqlite3
import sys
import tempfile
import threading
from collections import deque
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from filelock import FileLock, Timeout

from foammesh.core.case.locking import (
    LOCK_INFO_FILE as WINDOW_LOCK_INFO_FILE, CaseLockInfo, inspect_case_lock,
    write_case_lock_info,
)
from foammesh.core.jobs import JobManager
from foammesh.core.project import Event, EventBus, ProjectState
from foammesh.support.utils import replace_retrying

from .command_keys import CommandKeys
from .errors import (CaseLockedError, CaseNotCreatedError, CasePathNotFoundError,
                     CaseUnreadableError, EventReplayGapError,
                     ReadOnlySessionError, RevisionConflictError,
                     ValidationFailedError)
from .events import build_event
from .field_claims import FieldClaimRegistry
from .instrumentation import OwnerLoopMonitor
from .journal import JOURNAL_FILE_NAME, EventJournal
from .results import RevisionSnapshot
from .scheduler import CommandScheduler


logger = logging.getLogger(__name__)

_ACTIVE_WRITERS: set[Path] = set()
LOCK_FILE = 'facade.session.lock'
LOCK_INFO_FILE = 'facade.session.lock.json'
#: The lock of the case the window has open (``settings.local_settings``).
WINDOW_LOCK_FILE = 'case.lock'
SESSION_METADATA_FILE = 'facade.session.json'
FORCE_LOCK_PROBE_ENV = 'FOAMMESH_FORCE_LOCK_PROBE'
#: CR4. How many events the in-memory window keeps (the journal keeps more).
EVENT_WINDOW = 10_000
#: CR4. The marker a lagging ``events_after`` consumer receives first.
TRUNCATED_EVENT = 'events.truncated'


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')


def _app_version() -> str:
    try:
        from app_properties import APP_VERSION
    except ImportError:
        return ''
    return str(APP_VERSION)


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == 'win32':
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        handle = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        ctypes.windll.kernel32.CloseHandle(handle)
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _is_network_path(path: Path) -> bool:
    text = str(path)
    return text.startswith('\\\\') or text.startswith('//')


def probe_locking(directory: Path) -> tuple[bool, str]:
    """Prove sidecar file-lock and SQLite exclusion semantics on this volume.

    Returns ``(reliable, reason)``.  If exclusion cannot be demonstrated the
    caller must fall back to read-only rather than risking two journals or
    interleaved artifact mutations (§6.1).
    """
    directory = Path(directory)
    try:
        with tempfile.TemporaryDirectory(dir=directory, prefix='.foammesh-lock-probe-') as probe_dir:
            probe_path = Path(probe_dir)
            first = FileLock(probe_path / 'probe.lock')
            first.acquire(timeout=0)
            try:
                second = FileLock(probe_path / 'probe.lock')
                try:
                    second.acquire(timeout=0)
                except Timeout:
                    pass
                else:
                    second.release()
                    return False, 'file lock did not exclude a second holder'
            finally:
                first.release()

            database = probe_path / 'probe.sqlite3'
            writer = sqlite3.connect(database, timeout=0.05)
            try:
                writer.execute('PRAGMA journal_mode=WAL')
                writer.execute('CREATE TABLE probe (value INTEGER)')
                writer.execute('BEGIN IMMEDIATE')
                contender = sqlite3.connect(database, timeout=0.05)
                try:
                    contender.execute('BEGIN IMMEDIATE')
                except sqlite3.OperationalError:
                    pass
                else:
                    return False, 'sqlite did not exclude a concurrent immediate transaction'
                finally:
                    contender.close()
                writer.rollback()
            finally:
                writer.close()
    except (OSError, sqlite3.Error) as error:
        return False, f'locking probe failed: {error}'
    return True, 'file lock and sqlite exclusion verified'


def applied_edits(change_sets) -> list[dict]:
    """DP-6053. The edit records still applied, oldest first.

    Every transaction leaves one record: an edit, an undo or a redo. An
    undo takes the newest applied edit off, a redo puts back the one the
    last undo took, and a new edit drops what could have been redone, as
    the project's own undo stack does. What is left is what a revert may
    still take back, newest last.

    DP-7280. An undo or a redo names the transactions it moved. One of a mesh
    stage run, a geometry operation or an accepted step moves the edits folded
    into it, often none; counted as one edit, it dropped an edit that stands.
    """
    applied: list[dict] = []
    undone: list[dict] = []

    def move(record, source, target):
        taken = set(record['transactions_taken'])
        found = [item for item in source if item.get('transaction_id') in taken]
        source[:] = [item for item in source if item not in found]
        target.extend(found)

    for record in change_sets:
        kind = record.get('kind')
        if kind == 'edit':
            applied.append(record)
            undone.clear()
        elif kind in ('undo', 'redo') and 'transactions_taken' in record:
            move(record, *((applied, undone) if kind == 'undo'
                           else (undone, applied)))
        elif kind == 'undo' and applied:
            undone.append(applied.pop())
        elif kind == 'redo' and undone:
            applied.append(undone.pop())
    return applied


@contextmanager
def case_path_errors(path, *, create: bool = False):
    """DP-7289. Name what stopped a case from being opened or made at *path*.

    A missing folder, a folder with no case in it, a damaged project file and
    a denied one left the open as whatever the reader raised, which the local
    API answered as HTTP 500. A document with a value FoamMesh cannot read
    keeps its own error (a ``ValueError`` that says which one).
    """
    import yaml
    try:
        yield
    except (OSError, KeyError, AttributeError, TypeError, yaml.YAMLError) as error:
        details = {'path': str(path), 'exception': type(error).__name__}
        reason = ' '.join(str(getattr(error, 'strerror', None) or error).split())
        logger.warning('no case at %s', path, exc_info=True)
        if create:
            raise CaseNotCreatedError(
                f'No case can be made at {path}: {reason}.', details=details) from error
        if isinstance(error, FileNotFoundError) and not Path(path).exists():
            raise CasePathNotFoundError(
                f'{path} is not there, so it was not opened.', details=details) from error
        if isinstance(error, FileNotFoundError):
            raise CaseUnreadableError(
                f'{path} has no FoamMesh case in it, so it was not opened.',
                details=details) from error
        raise CaseUnreadableError(
            f'The case in {path} cannot be read, so it was not opened: {reason}.',
            details=details) from error


def _plain_copy(value):
    """The configuration DTO: the document copied, every dict's keys sorted.

    Plan 50 (DP-6341). This was a YAML round trip (``yaml.dump`` sorts keys,
    the safe loader rebuilds plain values). The document holds only plain
    YAML values -- the safe loader refused anything else -- so a sorted copy
    gives the same DTO: with 500 surfaces (1 MB) the round trip held the GUI
    thread 2 to 2.6 s (live w16-w18) for every caller after a change.
    """
    if isinstance(value, dict):
        return {key: _plain_copy(value[key]) for key in sorted(value)}
    if isinstance(value, list):
        return [_plain_copy(item) for item in value]
    return value


#: DP-6407. ``{session_id: (actor, source, correlation_id)}`` for the sessions
#: whose commands are raising events in this context. One variable for every
#: session; the mapping is replaced, never changed in place.
_EVENT_CONTEXT: ContextVar[dict] = ContextVar('foammesh_event_context', default={})
_NO_EVENT_IDENTITY = (None, None, None)


@dataclass
class CaseSession:
    case_path: Path
    storage_path: Path
    state: ProjectState
    read_only: bool = False
    session_id: str = ''
    case_id: str = ''

    def __post_init__(self):
        self.case_path = self.case_path.resolve()
        self.storage_path = self.storage_path.resolve()
        self.session_id = self.session_id or str(uuid4())
        self.case_id = self.case_id or str(uuid4())
        self.session_epoch = 1
        self.authored_revision = 0
        self.artifact_sequence = 0
        self.presentation_sequence = 0
        self.event_sequence = 0
        self.monitor = OwnerLoopMonitor()
        self.scheduler = CommandScheduler(monitor=self.monitor)
        self.field_claims = FieldClaimRegistry()
        self.jobs = JobManager(self.state.bus)
        self.journal: EventJournal | None = None
        self.autosave = None  # Plan 35 CR9 autosave journal (core.project.journal)
        #: DP-7759. Unsaved work an earlier session left, and what became of it.
        self.left_work = None
        self._owns_state = False
        self.change_sets: list[dict] = []
        self.read_only_reason: str | None = None
        self.presentation = None  # attached PresentationState when a desktop surface exists
        #: DP-2745. What carries a presentation op to the window that shows
        #: the case: ``renderer(operation, changed, parameters)``; None with
        #: no window.
        self.presentation_renderer = None
        #: DP-2851. ``observer(command, result)`` after each queued command
        #: ends with a result: how the window learns that a command it did
        #: not send (a local API run) has finished, so it can show what the
        #: command made the way it does for its own.
        self._command_observers: list = []
        #: DP-6454. ``(started, ended)`` pairs: ``started(command)`` when a
        #: queued command begins, ``ended(command, result, error)`` when it
        #: returns (``error`` None) or raises (``result`` None).
        self._lifecycle_observers: list = []
        #: DP-7756. The operation of the queued command that runs now.
        self.running_operation: str | None = None
        #: DP-8520. The mesh there was when the run going on began.
        self.mesh_before_run = None
        #: DP-7517. The open ``Project``: it looks at the files of the case
        #: before and after a command, to tell a change made outside FoamMesh.
        self.case_files = None
        #: DP-7515. Set by a window: ``await store(operation, what)`` stores
        #: what its pages hold and answers '' or why it could not.
        self.store_typed_values = None
        #: DP-9559. Draws a shape in the viewport without storing it, or with
        #: None takes that drawing away; the window sets it.
        self.draw_shape = None
        #: DP-8561. Set by a window: ``await record()`` writes the mode and
        #: cores of its header into the case, for the run about to start.
        self.record_run_resources = None
        #: DP-8377. Set by a window: ``follow(names)``, old name to new, puts
        #: a rename in what its pages hold and the case does not store yet.
        self.surfaces_renamed = None
        self._configuration_cache: tuple[int, dict] | None = None
        # CR4 (F4). The in-memory event list is a bounded window, not a
        # history: it held every line of solver output for the life of the
        # session. `_events_dropped_through` is the sequence of the newest
        # event evicted from the window, so a consumer behind it is told it
        # missed events instead of silently skipping them.
        self._events: deque[dict] = deque(maxlen=EVENT_WINDOW)
        self._events_dropped_through = 0
        #: The commands sent with an idempotency key, ended and running.
        self.command_keys = CommandKeys()
        self._closed = False
        #: DP-7290. Held while a worker thread reads the journal, so that a
        #: close waits for the read and leaves no reader on the file.
        self._journal_reading = threading.Lock()
        self._lock: FileLock | None = None
        self._window_lock: FileLock | None = None
        self._unsubscribers = [self.state.bus.subscribe(event, self._on_project_event) for event in (
            Event.TRANSACTION_APPLIED, Event.UNDONE, Event.REDONE,
            Event.ARTIFACT_GEOMETRY_CHANGED, Event.ARTIFACT_DICTIONARIES_CHANGED,
            Event.ARTIFACT_MESH_CHANGED,
            Event.ARTIFACT_QUALITY_CHANGED, Event.ARTIFACT_RESTORED,
            # CR4 (F4). JOB_OUTPUT is not recorded: the job's log file is the
            # record of its output (JOB_STARTED names it), and live readers
            # subscribe to the bus. A 100 MB log kept here twice was F4.
            Event.JOB_STARTED, Event.JOB_PROGRESS,
            Event.JOB_CANCEL_REQUESTED, Event.JOB_FINISHED, Event.JOB_FAILED,
            Event.JOB_CANCELLED, Event.OPERATION_STARTED, Event.OPERATION_SUCCEEDED,
            Event.OPERATION_FAILED, Event.OPERATION_RECOVERED,
        )]
        # DP-6676. The sizes a FoamCAD model filled follow the case: a level
        # is counted again inside the commit that moves the base cell, and
        # the record is read again after an Undo or a Redo.
        from foammesh.core.sizing.foamcad_fill import FillFollower
        self.sizing_fills = FillFollower(self.case_path, self.state)
        follow = getattr(self.state, 'follow_commits', None)
        if follow is not None:
            self._unsubscribers.append(follow(self.sizing_fills.after_commit))
        keep = getattr(self.state, 'keep_with_steps', None)
        if keep is not None:
            fills = self.sizing_fills
            keep('sizes', fills.rows, fills.hand_back,
                 opened=fills.opened, recovered=fills.recovered)
            # DP-8141. And whose the points of the regions are.
            from . import region_places
            keep('region_points', lambda: region_places.with_step(self),
                 lambda notes: region_places.hand_back(self, notes),
                 to_save=lambda: region_places.to_save(self),
                 opened=lambda notes: region_places.opened(self, notes),
                 recovered=lambda kept: region_places.recovered(self, kept))
        # DP-8943. A solid that is no zone any more: its surfaces get back
        # what they were.
        from .zone_takeback import ZoneRoles
        self.zone_roles = ZoneRoles()
        if follow is not None:
            self._unsubscribers.append(follow(self.zone_roles.after_commit))
        if keep is not None:
            zones = self.zone_roles
            keep('zone_roles', zones.rows, zones.hand_back,
                 opened=zones.hand_back, recovered=zones.recovered)
        self._unsubscribers += [
            self.state.bus.subscribe(event, self.sizing_fills.after_restore)
            for event in (Event.UNDONE, Event.REDONE)]
        # DP-7411. The default layer group stays on the walls of the case.
        from .default_layers import WallsFollower
        self.default_layers = WallsFollower(self.case_path)
        if follow is not None:
            self._unsubscribers.append(
                follow(self.default_layers.after_commit))
        # DP-8118. The default refinement group does, too.
        from .default_walls import RefinementFollower
        self.default_walls = RefinementFollower(self.case_path)
        if follow is not None:
            self._unsubscribers.append(
                follow(self.default_walls.after_commit))
        # DP-6678. A case with a cell-zone body: the modules its Export note
        # reads with are loaded now, at open, not in the page's first read
        # on the window's thread. A case with no such body loads nothing.
        try:
            from foammesh.core.geometry import zone_bodies
            if zone_bodies.has_zone_volume(self.state.db.data()):
                zone_bodies.warm()
        except Exception:                                    # noqa: BLE001
            pass

    @classmethod
    def open(cls, path: str | Path, *, create: bool = False,
             read_only_on_lock: bool = True, route=None,
             taken_ids=(), read_only: str | None = None) -> 'CaseSession':
        """Open the case at *path*. *taken_ids* are the case ids other open
        cases have: a copy of one of them is given an id of its own.
        *read_only* is why nothing of the case may be written (DP-9500)."""
        case_path = Path(path).resolve()
        from foammesh.db.configurations import Configurations, FILE_NAME
        # DP-7757. The case the window opens: settings in ``foammesh`` beside
        # its ``project.json``. An older case is completed, unless another
        # program has it open or its folder cannot be written; it is then
        # opened where it is. Settings that cannot be read are refused below.
        from foammesh.core.case import sidecar
        try:
            if read_only is None:
                sidecar.complete(case_path)
        except Exception as error:  # noqa: BLE001
            import logging
            logging.getLogger(__name__).info(
                'the case in %s keeps its older layout: %s', case_path, error)
        storage_path = sidecar.storage_folder(case_path)
        if create:
            storage_path.mkdir(parents=True, exist_ok=True)
        # Keep the facade importable in a headless service process. The legacy
        # configuration implementation currently uses Qt primitives, so load it
        # only when a persistent legacy configuration is actually opened.
        from foammesh.db.configurations_schema import schema
        db = Configurations(schema)
        config_path = storage_path / FILE_NAME
        created = not config_path.exists()
        if not created:
            db.load(storage_path)
        elif create:
            db.create(storage_path)
            if route is not None:
                # Plan 54 R1. The mesher and the target are in the first
                # configuration a session reads: the case is made with them.
                from foammesh.core.case import route as case_route
                case_route.write_new(db, route)
        else:
            raise FileNotFoundError(f'FoamMesh configuration does not exist: {config_path}')
        bus = EventBus()
        session = cls(case_path, storage_path, ProjectState(db, bus=bus))
        from foammesh.core.project.history_files import load_history
        load_history(storage_path, session.state)
        session._owns_state = True
        if read_only is None:
            session._probe_volume(read_only_on_lock)
        else:
            session.read_only, session.read_only_reason = True, read_only
        if not session.read_only:
            session._acquire_writer(read_only_on_lock)
        if not session.read_only and config_path.exists():
            # DP-691. An old case's Parallel Environment count moves onto
            # Meshing resources, the only core-count input, once.
            from foammesh.settings.local_settings import carryLegacyCoreCount
            try:
                carryLegacyCoreCount(storage_path, db)
            except Exception:  # noqa: BLE001 - never block opening a case
                pass
        try:
            session._load_or_create_identity(taken_ids)
            if not session.read_only:
                if created and sidecar.is_incomplete(case_path):
                    sidecar.write_metadata(case_path, session.case_id)
                session._start_journal()
            session.configuration()  # warm the DTO cache before the first command
        except BaseException:
            # DP-7289. A case that did not open is not left locked. What its
            # last session never saved stays for the next open to offer.
            if session.autosave is not None:
                session.autosave.close()
            if session.journal is not None:
                session.journal.close()
            session._release_writer()
            raise
        from . import mesher_results
        mesher_results.opened(session)                          # DP-7874
        session._emit('case.opened', path=str(case_path), read_only=session.read_only,
                      read_only_reason=session.read_only_reason)
        return session

    @classmethod
    def from_state(cls, case_path: str | Path, state: ProjectState, *, storage_path: str | Path | None = None,
                   read_only: bool = False, jobs: JobManager | None = None,
                   journal: EventJournal | None = None) -> 'CaseSession':
        """Adapt an already-open project without making another state owner.

        *journal* is one :meth:`prepare_journal` already set up off the owner
        loop (DP-2714); without it the journal is set up here.
        """
        case_path = Path(case_path).resolve()
        session = cls(case_path, Path(storage_path or case_path), state, read_only=read_only)
        if jobs is not None:
            session.jobs = jobs
        session._load_or_create_identity()
        if not read_only:
            session._start_journal(journal)
        session.configuration()  # warm the DTO cache before the first command
        from . import mesher_results
        mesher_results.opened(session)                          # DP-7874
        session._emit('case.attached', path=str(case_path), read_only=read_only)
        return session

    @property
    def revisions(self) -> RevisionSnapshot:
        return RevisionSnapshot(self.session_epoch, self.authored_revision,
                                self.artifact_sequence, self.presentation_sequence)

    def configuration(self) -> dict:
        """Configuration DTO cached per authored revision; treat as immutable."""
        cached = self._configuration_cache
        if cached is not None and cached[0] == self.authored_revision:
            return cached[1]
        with self.monitor.measure('snapshot_build'):
            configuration = _plain_copy(self.state.db.data())
        self._configuration_cache = (self.authored_revision, configuration)
        return configuration

    def snapshot(self) -> dict:
        return {
            'session_id': self.session_id, 'case_id': self.case_id,
            'case_path': str(self.case_path), 'storage_path': str(self.storage_path),
            'read_only': self.read_only, 'revisions': self.revisions.to_dict(),
            'configuration': self.configuration(),
            'warnings': self.warnings(),
        }

    def warnings(self) -> list[str]:
        """DP-7797. What has to be known about the opened case before it is
        saved: its project file lacks its last save."""
        from foammesh.core.case import project_files
        # Asked first of what is held in memory: finding the case's own file
        # reads the disk (DP-6467), and nearly every file has nothing to say.
        if not any(held.notice for held in project_files.open_sessions()):
            return []
        held = project_files.session_for(self.case_path)
        return [held.notice] if held is not None and held.notice else []

    async def snapshot_json(self) -> str:
        """Encode the snapshot off the owner loop from the immutable DTO."""
        snapshot = self.snapshot()
        return await asyncio.to_thread(json.dumps, snapshot, sort_keys=True, default=str)

    async def refresh_configuration_cache(self) -> None:
        """Rebuild the immutable configuration DTO off the owner loop.

        Called from the serialized command path after a mutation, so the next
        command slice reads a warm cache instead of parsing the configuration
        on the Qt loop.  Safe because the scheduler still serializes access.
        """
        cached = self._configuration_cache
        if cached is not None and cached[0] == self.authored_revision:
            return
        revision = self.authored_revision
        configuration = await asyncio.to_thread(
            _plain_copy, self.state.db.data())
        if self.authored_revision == revision:
            self._configuration_cache = (revision, configuration)

    def require_writable(self):
        if self.read_only:
            raise ReadOnlySessionError('case session is read-only', details={
                'case_id': self.case_id, 'reason': self.read_only_reason})

    def latest_change_set(self) -> dict | None:
        return self.change_sets[-1] if self.change_sets else None

    def applied_edits(self) -> list[dict]:
        """DP-6053. The edit records still applied, oldest first."""
        return applied_edits(self.change_sets)

    def attach_presentation(self, state, renderer=None) -> None:
        """Attach a desktop rendering surface so presentation ops are available.

        ``renderer`` is called with each accepted op, what it changed and its
        parameters, and applies it to the window; it raises
        ValidationFailedError for a part the window does not hold, and then
        the state is left as it was.
        """
        self.presentation = state
        self.presentation_renderer = renderer

    def observe_commands(self, observer):
        """DP-2851. Call ``observer(command, result)`` after each queued
        command returns a result; returns the undo."""
        self._command_observers.append(observer)

        def forget():
            try:
                self._command_observers.remove(observer)
            except ValueError:
                pass
        return forget

    def observe_command_lifecycle(self, started, ended):
        """DP-6454. Hear every queued command start and end; returns the undo.

        Unlike :meth:`observe_commands`, the end is heard whether the command
        returned or raised, so a window showing a run started elsewhere is
        never left showing it running.
        """
        pair = (started, ended)
        self._lifecycle_observers.append(pair)

        def forget():
            try:
                self._lifecycle_observers.remove(pair)
            except ValueError:
                pass
        return forget

    def refuse_outside_change(self) -> None:
        """DP-7517. Nothing is written over what another program changed."""
        changed = self.case_files.outsideChanges() if self.case_files else ()
        if changed:
            raise ValidationFailedError(
                'The case changed outside FoamMesh: ' + ', '.join(changed)
                + '. Nothing was saved. Use File → Save to choose what to '
                'keep.', details={'error': 'case_changed_outside',
                                  'changed': list(changed)})

    async def typed_values_stored(self, command) -> None:
        """DP-7515. Store what is typed in the window before *command* uses
        the settings; a value that cannot be stored stops the command."""
        store = self.store_typed_values
        if store is None:
            return
        from .typed_values import mesher_changed_by, started_by
        what = (started_by(command.operation, command.parameters)
                or mesher_changed_by(self, command))            # DP-7980
        refusal = await store(command.operation, what) if what else ''
        if refusal:
            raise ValidationFailedError(refusal, details={
                'error': 'typed_value_not_saved',
                'operation': command.operation})

    async def run_resources_recorded(self, command):
        """DP-8561. A run takes the cores the window's header shows, whoever
        started it: 2 were set there, and a run started by a connected
        program took 15. Returns *command*; a revision it names goes by this
        write, which is not a change of what is meshed."""
        from .typed_values import TAKES_CORES
        record = self.record_run_resources
        if record is None or command.operation not in TAKES_CORES:
            return command
        self.assert_revision(command.expected_revision)
        try:
            await record()
        except ValueError as error:
            raise ValidationFailedError(str(error), details={
                'error': 'run_resources_not_recorded',
                'operation': command.operation}) from error
        return command if command.expected_revision is None else replace(
            command, expected_revision=self.authored_revision)

    @property
    def is_closed(self) -> bool:
        """Whether the case was let go; nothing more is written to it."""
        return self._closed

    def notify_command_started(self, command) -> None:
        """DP-6454. A queued command is starting; a failing observer is logged."""
        for started, _ended in list(self._lifecycle_observers):
            try:
                started(command)
            except Exception:                               # noqa: BLE001
                logger.exception('lifecycle observer failed for %s',
                                 getattr(command, 'operation', '?'))

    def notify_command_ended(self, command, result=None, error=None) -> None:
        """DP-6454. A queued command returned or raised."""
        for _started, ended in list(self._lifecycle_observers):
            try:
                ended(command, result, error)
            except Exception:                               # noqa: BLE001
                logger.exception('lifecycle observer failed for %s',
                                 getattr(command, 'operation', '?'))

    def notify_command(self, command, result) -> None:
        """Tell the observers a command ended; one that fails is logged."""
        for observer in list(self._command_observers):
            try:
                observer(command, result)
            except Exception:                               # noqa: BLE001
                logger.exception('command observer failed for %s',
                                 getattr(command, 'operation', '?'))

    def presentation_snapshot(self) -> dict:
        """DP-2745. The presentation as the window shows it now."""
        if self.presentation is None:
            return {'attached': False}
        refresh = getattr(self.presentation_renderer, 'refresh', None)
        if callable(refresh):
            refresh(self.presentation)
        return self.presentation.to_dict()

    def bump_presentation(self, event: str, **payload) -> int:
        """Advance the presentation sequence and emit a memory-only event."""
        self.presentation_sequence += 1
        self._emit(event, durable=False, **payload)
        return self.presentation_sequence

    def assert_revision(self, expected_revision: int | None):
        if expected_revision is not None and expected_revision != self.authored_revision:
            raise RevisionConflictError('case configuration changed', details={
                'expected_revision': expected_revision,
                'current_revision': self.authored_revision,
            })

    def get_idempotent(self, key: str | None, fingerprint: str | None = None):
        return self.command_keys.result(key, fingerprint)

    def remember_idempotent(self, key: str | None, fingerprint: str, result) -> None:
        self.command_keys.remember(key, fingerprint, result)

    def _event_identity(self) -> tuple[dict | None, str | None, str | None]:
        return _EVENT_CONTEXT.get().get(self.session_id, _NO_EVENT_IDENTITY)

    def _set_event_identity(self, identity: tuple):
        """DP-6407. Set this session's identity in the one shared variable.

        A ContextVar made per session stayed a key of every long-lived context
        it was set in (the window's loop, the command threads) after the
        session closed: one node a project opened. The shared variable holds
        only the sessions that have an identity set now.
        """
        held = dict(_EVENT_CONTEXT.get())
        if identity == _NO_EVENT_IDENTITY:
            held.pop(self.session_id, None)
        else:
            held[self.session_id] = identity
        return _EVENT_CONTEXT.set(held)

    def set_event_context(self, command) -> tuple:
        """Raise this command's events as its own; returns what it replaced.

        DP-6666. Hand the returned identity to :meth:`clear_event_context`
        when the command ends, so a command run inside another (a facade
        call made from a subscriber the executor calls directly) puts the
        outer command's source back instead of leaving it with none.
        """
        previous = self._event_identity()
        self._set_event_identity((
            {'id': command.actor.id, 'kind': command.actor.kind.value},
            command.source.value, command.correlation_id or command.command_id))
        return previous

    def event_source(self) -> str | None:
        """The source of the command whose events are being raised now.

        DP-2730. 'rest' while a local API command runs, so a window can tell
        a change it made itself from one made over the API.
        """
        return self._event_identity()[1]

    def clear_event_context(self, previous: tuple = _NO_EVENT_IDENTITY) -> None:
        """End a command's identity, restoring ``previous`` (DP-6666).

        Called bare it clears: the window's draw tasks hand back an identity
        they inherited from an API command on purpose.
        """
        self._set_event_identity(previous)

    def emit_as(self, event: str, *, actor: dict | None, source: str | None,
                correlation_id: str | None, **payload) -> None:
        """Emit a background fact with its captured initiating identity."""
        token = self._set_event_identity((actor, source, correlation_id))
        try:
            self._emit(event, **payload)
        finally:
            _EVENT_CONTEXT.reset(token)

    def events_after(self, sequence: int, *, limit: int = 1_000) -> list[dict]:
        if self.journal is None:
            return self._window_after(sequence, limit)
        self.journal.flush()
        earliest = self.journal.earliest_sequence()
        if earliest is not None and sequence < earliest - 1:
            raise EventReplayGapError('requested event cursor is no longer retained', details={
                'after_sequence': sequence, 'earliest_sequence': earliest,
                'latest_sequence': self.event_sequence, 'resync_required': True,
            })
        return self.journal.after(sequence, limit=limit)

    def newest_events(self, prefixes: tuple[str, ...], *, limit: int) -> list[dict]:
        """The newest events kept whose name starts with one of *prefixes*."""
        if self.journal is None:
            return [event for event in self._events
                    if event['event'].startswith(prefixes)][-limit:]
        # DP-7290. Read off the loop as well, so a close waits for it.
        with self._journal_reading:
            if self._closed:
                return []
            self.journal.flush()
            return self.journal.newest(prefixes, limit=limit)

    async def read_events_after(self, sequence: int, *, limit: int = 1_000) -> list[dict]:
        """DP-7290. :meth:`events_after` with the journal read off the loop.

        Nothing is read once the case has closed: its folder may be on its
        way out, and a reader would keep a file of it open.
        """
        if self.journal is None:
            return self._window_after(sequence, limit)

        def read():
            with self._journal_reading:
                return [] if self._closed else self.events_after(sequence, limit=limit)
        return await asyncio.to_thread(read)

    def closing_events(self, sequence: int) -> list[dict]:
        """DP-7290. What a closed case still said after ``sequence``, from
        memory; the events its journal never held are left out."""
        return [event for event in self._events if event['sequence'] > sequence
                and not (self.journal is not None
                         and event['event'].startswith('presentation.'))]

    def _window_after(self, sequence: int, limit: int) -> list[dict]:
        """Events after ``sequence`` from the bounded in-memory window.

        CR4. A consumer whose cursor predates the window gets one
        ``events.truncated`` marker first. Its ``sequence`` is the newest
        evicted event's, so a cursor that follows the returned sequences moves
        past the gap and is told about it exactly once.
        """
        if limit <= 0:
            return []
        found: list[dict] = []
        if sequence < self._events_dropped_through:
            found.append({
                'event': TRUNCATED_EVENT, 'sequence': self._events_dropped_through,
                'truncated': True, 'resync_required': True,
                'session_id': self.session_id, 'case_id': self.case_id,
                'payload': {
                    'after_sequence': sequence,
                    'earliest_sequence': self._events_dropped_through + 1,
                    'latest_sequence': self.event_sequence,
                },
            })
        if self._events and self._events[-1]['sequence'] > sequence:
            for event in self._events:
                if event['sequence'] > sequence:
                    found.append(event)
                    if len(found) >= limit:
                        break
        return found[:limit]

    async def flush_events(self) -> int:
        """Write the events of the command that has just ended.

        DP-8043. The command has done its work by now, so events that cannot
        be written do not fail it: they stay in memory for the next write.
        """
        if self.journal is None:
            return 0
        try:
            return await self.journal.flush_off_loop()
        except sqlite3.Error as error:
            self._events_not_written(error)
            return 0

    def _events_not_written(self, error) -> None:
        logger.warning('the events of %s are not written yet: %s',
                       self.case_path, error)

    def save_state(self) -> None:
        """Write the configuration, and the history beside it (DP-7237)."""
        from foammesh.core.project.history_files import save_history
        self.state.db.save()
        save_history(self.storage_path, self.state)

    def close(self, *, save: bool = True, keep_unsaved: bool = False) -> None:
        """*keep_unsaved* (DP-7759): nobody has said what becomes of the
        changes since the last save, so they are offered at the next open."""
        if self._closed:
            return
        self._closed = True
        if save and not self.read_only:
            self.save_state()
        if self._owns_state and self.autosave is not None:
            # An orderly close: this session's unsaved change sets were
            # either saved above or declined, so they are not a crash.
            self.autosave.close(discard=not keep_unsaved)
        records = getattr(getattr(self.state, 'db', None), 'savedRecords', None)
        if self._owns_state and records is not None and not self.read_only:
            self._records_step(lambda: records.closed(
                declined=not save and not keep_unsaved,
                changed=self.state.db.isModified()))
        from foammesh.core.sizing import staging
        staging.forget(self.case_path)                          # DP-8215
        self._emit('case.closed', path=str(self.case_path))
        if self.journal is not None:
            with self._journal_reading:
                try:
                    self.journal.close()
                except sqlite3.Error as error:      # DP-8043: still closed
                    self._events_not_written(error)
        for unsubscribe in self._unsubscribers:
            unsubscribe()
        self._release_writer()

    def _release_writer(self) -> None:
        if self._lock is not None:
            info = self.storage_path / LOCK_INFO_FILE
            if info.exists():
                info.unlink(missing_ok=True)
            (self.storage_path / WINDOW_LOCK_INFO_FILE).unlink(missing_ok=True)
            self._window_lock.release()
            self._lock.release()
            _ACTIVE_WRITERS.discard(self.case_path)
            self._lock = None

    async def aclose(self, *, save: bool = True) -> None:
        """Orderly async shutdown for desktop/headless owner loops."""
        await self.scheduler.close()
        await self.flush_events()
        self.close(save=save)

    def _probe_volume(self, read_only_on_lock: bool) -> None:
        """Writable network-share use requires a proven locking probe (§6.1)."""
        if not (_is_network_path(self.case_path) or os.environ.get(FORCE_LOCK_PROBE_ENV)):
            return
        reliable, reason = probe_locking(self.storage_path)
        if not reliable:
            self._locked(read_only_on_lock, f'cross-process locking is unreliable here: {reason}')

    def _acquire_writer(self, read_only_on_lock: bool) -> None:
        if self.case_path in _ACTIVE_WRITERS:
            self._locked(read_only_on_lock, 'a writable session already owns this case in this process',
                         owner=self._read_lock_info())
            return
        # DP-7461: released by whichever thread closes the case.
        lock = FileLock(self.storage_path / LOCK_FILE, thread_local=False)
        try:
            lock.acquire(timeout=0)
        except Timeout:
            self._locked(read_only_on_lock, 'another FoamMesh process owns this case',
                         owner=self._read_lock_info())
            return
        # DP-7770. The lock the window holds on its case. Neither looked at
        # the other's, so both wrote one case, and a window that started
        # took the working folder of a file this session had open for one
        # nobody used.
        window = FileLock(self.storage_path / WINDOW_LOCK_FILE, thread_local=False)
        try:
            window.acquire(timeout=0)
        except Timeout:
            lock.release()
            holder = inspect_case_lock(self.storage_path).info
            self._locked(read_only_on_lock, 'a FoamMesh window has this case open',
                         owner=None if holder is None else asdict(holder))
            return
        self._lock, self._window_lock = lock, window
        write_case_lock_info(self.storage_path, CaseLockInfo.current(_app_version()))
        _ACTIVE_WRITERS.add(self.case_path)
        info = {
            'pid': os.getpid(), 'host': socket.gethostname(), 'session_id': self.session_id,
            'started_at': _now(), 'case_path': str(self.case_path),
        }
        (self.storage_path / LOCK_INFO_FILE).write_text(
            json.dumps(info, indent=2, sort_keys=True) + '\n', encoding='utf-8')

    def _read_lock_info(self) -> dict | None:
        """Best-effort owner metadata for structured case_locked results."""
        path = self.storage_path / LOCK_INFO_FILE
        try:
            info = json.loads(path.read_text(encoding='utf-8')) if path.exists() else None
        except (OSError, ValueError, json.JSONDecodeError):
            return None
        if isinstance(info, dict):
            pid = info.get('pid')
            if isinstance(pid, int) and info.get('host') == socket.gethostname():
                # The OS releases a crashed writer's lock, so a dead pid here
                # only means the info sidecar is stale, never that the case is
                # safe to force-unlock while the lock itself is still held.
                info['owner_alive'] = _pid_alive(pid)
            return info
        return None

    def _locked(self, read_only_on_lock: bool, reason: str, *, owner: dict | None = None) -> None:
        if not read_only_on_lock:
            details = {'case_path': str(self.case_path)}
            if owner is not None:
                details['owner'] = owner
            raise CaseLockedError(reason, details=details)
        self.read_only = True
        self.read_only_reason = reason

    @staticmethod
    def prepare_journal(storage_path: str | Path) -> EventJournal:
        """Set up a case's event journal; plain SQLite, safe off the owner loop.

        DP-2714. MEASURED: the journal's first set-up (WAL switch and table
        create) held the GUI thread 3.84 s of a case create on a loaded disk.

        DP-6480. Opening a case held it 20.2 s here (measured live). The
        journal's last event, which the session continues the numbering
        from, is read here as well, so attaching reads nothing. Nothing else
        writes the journal between this and the attach: the session that
        would is the one being attached, and the case lock is held.
        """
        journal = EventJournal(Path(storage_path) / JOURNAL_FILE_NAME)
        latest = journal.latest_sequence()
        last = journal.after(latest - 1, limit=1) if latest else []
        journal.opened_tail = (latest, last[0]['revisions'] if last else None)
        return journal

    def _start_journal(self, journal: EventJournal | None = None) -> None:
        tail = None
        target = self.storage_path / JOURNAL_FILE_NAME
        # DP-6480. The same path needs no resolve (a disk read) to be judged.
        if journal is not None and (journal.path == target or (
                journal.path.resolve() == target.resolve())):
            journal.monitor = self.monitor
            self.journal = journal
            tail = getattr(journal, 'opened_tail', None)
            journal.opened_tail = None
        else:
            self.journal = EventJournal(self.storage_path / JOURNAL_FILE_NAME, monitor=self.monitor)
        self._start_autosave()
        if tail is not None:
            # DP-6480. Read off the GUI thread by prepare_journal.
            self.event_sequence, previous = tail
        else:
            self.event_sequence = self.journal.latest_sequence()
            previous = None
            if self.event_sequence:
                previous = self.journal.after(
                    self.event_sequence - 1, limit=1)[0]['revisions']
        if self.event_sequence and previous is not None:
            self.authored_revision = int(previous['authored_revision'])
            self.artifact_sequence = int(previous['artifact_sequence'])
            self.presentation_sequence = int(previous['presentation_sequence'])

    def _start_autosave(self) -> None:
        """Plan 35 CR9. Attach the project's autosave; never block the open."""
        from foammesh.core.project.journal import Autosave
        try:
            self.autosave = Autosave.attach(
                self.state, self.storage_path, case_id=self.case_id)
        except Exception:  # noqa: BLE001 - an unreadable journal must not stop the case
            import logging
            logging.getLogger(__name__).warning(
                'autosave journal unavailable for %s', self.storage_path, exc_info=True)
            self.autosave = None
        records = self._open_records()
        # DP-8139. After the journal, whose offer keeps the records as the
        # stopped session left them.
        opened = getattr(self.state, 'opened_beside', None)
        if opened is not None:
            opened()
        if records is not None:
            self._records_step(records.settled)

    def _open_records(self):
        """DP-8156. The geometry and the other records of the case, as they
        were saved with the settings just read. None when the open project
        is attached again."""
        db = getattr(self.state, 'db', None)
        if self.read_only or getattr(db, '_path', None) is None:
            return None
        from foammesh.core.project.saved_records import SavedRecords
        from foammesh.db.file_db import readBeside
        records, new = SavedRecords.attach(db, self.case_path, self.storage_path)
        waiting = False
        if self.autosave is not None:
            self.autosave.records = records
            waiting = self.autosave.pending_recovery() is not None
        if not new:
            return None
        self._records_step(lambda: records.opened(
            waiting=waiting, never_saved=lambda: readBeside(db._path) == {}))
        return records

    def _records_step(self, step) -> None:
        try:
            step()
        except (OSError, ValueError, KeyError, TypeError):
            # The case opens and closes with what is there.
            logger.warning('the saved records of %s could not be used',
                           self.case_path, exc_info=True)

    def _load_or_create_identity(self, taken_ids=()) -> None:
        """Keep the case ID durable while each open receives a new epoch."""
        path = self.storage_path / SESSION_METADATA_FILE
        try:
            stored = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}
        except (OSError, ValueError, json.JSONDecodeError):
            stored = {}
        if isinstance(stored.get('case_id'), str):
            # DP-7279. A copy made by hand carries the original's id; with
            # both open it would take the original's place in the facade.
            if stored['case_id'] not in taken_ids:
                self.case_id = stored['case_id']
        previous_epoch = int(stored.get('session_epoch', 0) or 0)
        self.session_epoch = previous_epoch + 1 if not self.read_only else max(previous_epoch, 1)
        if self.read_only:
            return
        payload = {'case_id': self.case_id, 'session_epoch': self.session_epoch}
        temporary = path.with_suffix('.json.tmp')
        try:
            temporary.write_text(json.dumps(payload, indent=2, sort_keys=True) + '\n', encoding='utf-8')
            replace_retrying(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)

    def _record_change_set(self, kind: str, payload: dict) -> None:
        actor, source, correlation_id = self._event_identity()
        transaction = payload.get('transaction')
        # Plan 35 CR9. seq is assigned here, on the thread that applied the
        # change and at the moment it applied, so seq order is apply order.
        seq = None
        if self.autosave is not None:
            try:
                seq = self.autosave.record(
                    kind, action=getattr(transaction, 'action', ''),
                    tx_id=getattr(transaction, 'tx_id', None),
                    timestamp=getattr(transaction, 'timestamp', None))
            except Exception:  # noqa: BLE001 - never fail the edit itself
                import logging
                logging.getLogger(__name__).exception('autosave could not journal a change set')
        self.change_sets.append({
            'change_set_id': correlation_id or str(uuid4()),
            'kind': kind, 'actor': actor, 'source': source,
            'authored_revision': self.authored_revision,
            'transaction_id': getattr(transaction, 'tx_id', None),
            'seq': seq,
        })
        if kind in ('undo', 'redo'):
            # DP-7280. The step has just moved: an undone one is the next
            # Redo, a redone one the next Undo.
            history = self.state.history
            self.change_sets[-1]['transactions_taken'] = list(
                history.redo_transactions() if kind == 'undo'
                else history.undo_transactions())

    def _on_project_event(self, *, event: str, **payload) -> None:
        if event in (Event.TRANSACTION_APPLIED, Event.UNDONE, Event.REDONE):
            self.authored_revision += 1
            self._configuration_cache = None
            if payload.get('step') is False:                    # DP-8657
                return self._emit(event, **payload)
            self._record_change_set({Event.TRANSACTION_APPLIED: 'edit', Event.UNDONE: 'undo',
                                     Event.REDONE: 'redo'}[event], payload)
        elif event in (Event.ARTIFACT_GEOMETRY_CHANGED, Event.ARTIFACT_DICTIONARIES_CHANGED,
                       Event.ARTIFACT_MESH_CHANGED,
                       Event.ARTIFACT_QUALITY_CHANGED, Event.ARTIFACT_RESTORED):
            self.artifact_sequence += 1
        self._emit(event, **payload)

    def _emit(self, event: str, *, durable: bool = True, **payload) -> None:
        self.event_sequence += 1
        actor, source, correlation_id = self._event_identity()
        envelope = build_event(sequence=self.event_sequence, event=event,
                               session_id=self.session_id, case_id=self.case_id,
                               revisions=self.revisions, payload=payload,
                               actor=actor, source=source, correlation_id=correlation_id)
        if len(self._events) == self._events.maxlen:
            self._events_dropped_through = self._events[0]['sequence']
        self._events.append(envelope.to_dict())
        # Presentation events are memory-only; only durable facts reach the
        # reconnect journal (§6.10).
        if durable and self.journal is not None:
            self.journal.append(envelope)
