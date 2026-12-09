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
from collections import deque
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from filelock import FileLock, Timeout

from foammesh.core.jobs import JobManager
from foammesh.core.project import Event, EventBus, ProjectState

from .errors import (CaseLockedError, EventReplayGapError, IdempotencyConflictError,
                     ReadOnlySessionError, RevisionConflictError)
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
SESSION_METADATA_FILE = 'facade.session.json'
FORCE_LOCK_PROBE_ENV = 'FOAMMESH_FORCE_LOCK_PROBE'
#: CR4. How many events the in-memory window keeps (the journal keeps more).
EVENT_WINDOW = 10_000
#: CR4. The marker a lagging ``events_after`` consumer receives first.
TRUNCATED_EVENT = 'events.truncated'


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')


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
    """
    applied: list[dict] = []
    undone: list[dict] = []
    for record in change_sets:
        kind = record.get('kind')
        if kind == 'edit':
            applied.append(record)
            undone.clear()
        elif kind == 'undo' and applied:
            undone.append(applied.pop())
        elif kind == 'redo' and undone:
            applied.append(undone.pop())
    return applied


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
        self._configuration_cache: tuple[int, dict] | None = None
        # CR4 (F4). The in-memory event list is a bounded window, not a
        # history: it held every line of solver output for the life of the
        # session. `_events_dropped_through` is the sequence of the newest
        # event evicted from the window, so a consumer behind it is told it
        # missed events instead of silently skipping them.
        self._events: deque[dict] = deque(maxlen=EVENT_WINDOW)
        self._events_dropped_through = 0
        self._idempotency: dict[str, tuple[str, object]] = {}
        self._closed = False
        self._lock: FileLock | None = None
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
        self._unsubscribers += [
            self.state.bus.subscribe(event, self.sizing_fills.after_restore)
            for event in (Event.UNDONE, Event.REDONE)]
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
             read_only_on_lock: bool = True, route=None) -> 'CaseSession':
        case_path = Path(path).resolve()
        from foammesh.db.configurations import Configurations, FILE_NAME
        sidecar = case_path / 'foammesh'
        if (sidecar / FILE_NAME).is_file():
            storage_path = sidecar
        elif (case_path / FILE_NAME).is_file():
            storage_path = case_path
        else:
            storage_path = sidecar if sidecar.is_dir() else case_path
        if create:
            storage_path.mkdir(parents=True, exist_ok=True)
        # Keep the facade importable in a headless service process. The legacy
        # configuration implementation currently uses Qt primitives, so load it
        # only when a persistent legacy configuration is actually opened.
        from foammesh.db.configurations_schema import schema
        db = Configurations(schema)
        config_path = storage_path / FILE_NAME
        if config_path.exists():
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
        session._owns_state = True
        session._probe_volume(read_only_on_lock)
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
        session._load_or_create_identity()
        if not session.read_only:
            session._start_journal()
        session.configuration()  # warm the DTO cache before the first command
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
        }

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
        entry = self._idempotency.get(key) if key else None
        if entry is None:
            return None
        stored_fingerprint, result = entry
        if fingerprint is not None and stored_fingerprint != fingerprint:
            raise IdempotencyConflictError('idempotency key was used for a different command', details={
                'idempotency_key': key,
            })
        return result

    def remember_idempotent(self, key: str | None, fingerprint: str, result) -> None:
        if key:
            self._idempotency[key] = (fingerprint, result)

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
        return 0 if self.journal is None else await self.journal.flush_off_loop()

    def close(self, *, save: bool = True) -> None:
        if self._closed:
            return
        self._closed = True
        if save and not self.read_only:
            self.state.db.save()
        if self._owns_state and self.autosave is not None:
            # An orderly close: this session's unsaved change sets were
            # either saved above or declined, so they are not a crash.
            self.autosave.close(discard=True)
        self._emit('case.closed', path=str(self.case_path))
        if self.journal is not None:
            self.journal.close()
        for unsubscribe in self._unsubscribers:
            unsubscribe()
        if self._lock is not None:
            info = self.storage_path / LOCK_INFO_FILE
            if info.exists():
                info.unlink(missing_ok=True)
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
        lock = FileLock(self.storage_path / LOCK_FILE)
        try:
            lock.acquire(timeout=0)
        except Timeout:
            self._locked(read_only_on_lock, 'another FoamMesh process owns this case',
                         owner=self._read_lock_info())
            return
        self._lock = lock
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
            self.autosave = Autosave.attach(self.state, self.storage_path)
        except Exception:  # noqa: BLE001 - an unreadable journal must not stop the case
            import logging
            logging.getLogger(__name__).warning(
                'autosave journal unavailable for %s', self.storage_path, exc_info=True)
            self.autosave = None

    def _load_or_create_identity(self) -> None:
        """Keep the case ID durable while each open receives a new epoch."""
        path = self.storage_path / SESSION_METADATA_FILE
        try:
            stored = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}
        except (OSError, ValueError, json.JSONDecodeError):
            stored = {}
        if isinstance(stored.get('case_id'), str):
            self.case_id = stored['case_id']
        previous_epoch = int(stored.get('session_epoch', 0) or 0)
        self.session_epoch = previous_epoch + 1 if not self.read_only else max(previous_epoch, 1)
        if self.read_only:
            return
        payload = {'case_id': self.case_id, 'session_epoch': self.session_epoch}
        temporary = path.with_suffix('.json.tmp')
        try:
            temporary.write_text(json.dumps(payload, indent=2, sort_keys=True) + '\n', encoding='utf-8')
            os.replace(temporary, path)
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

    def _on_project_event(self, *, event: str, **payload) -> None:
        if event in (Event.TRANSACTION_APPLIED, Event.UNDONE, Event.REDONE):
            self.authored_revision += 1
            self._configuration_cache = None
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
