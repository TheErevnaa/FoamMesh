"""The case mutation lease (Plan 37 UF5, DP-1039).

Plan 35 left one durable record per *run* (:mod:`.run_records`) and a job
manager, but nothing case-wide: a check could read ``constant/polyMesh``
while a mesher rewrote it, and nothing stopped an unlock from moving files
under a running worker. This module is that case-wide lock.

It is a readers/writer lease, one per case directory:

* ``exclusive`` -- a mesher run, a mesh-writing operation, unlock and undo.
  Nothing else may hold the case at the same time.
* ``shared`` -- checks and worker jobs that read the mesh. Any number may
  hold the case together; none may while an exclusive holder does.

Holders are kept in memory (a registry keyed by the resolved case path) and
mirrored to ``<case>/foammesh/lease.json`` so another FoamMesh process (the
CLI, a second GUI) sees them, and so a crash leaves evidence behind. A holder
whose process is dead is reclaimed on the next acquisition and reported;
whatever it half wrote is Plan 35's run records' business (the recovery gate
restores it before any new run starts). A holder on another computer cannot
be asked whether it still runs, so it keeps the case until a person takes the
case over (:func:`take_over`); each holder renews its entry every minute, and
the refusal says when it last did.

The lease is re-entrant inside one logical flow: an asyncio task (or thread
started through ``asyncio.to_thread``) that already holds the case may take it
again -- a pipeline holding it exclusively runs its stages, and a shared
holder may upgrade to exclusive when it is the only holder.
"""
from __future__ import annotations

import asyncio
import contextlib
import contextvars
import json
import logging
import os
import socket
import threading
import time
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from .process_control import is_running

logger = logging.getLogger(__name__)

EXCLUSIVE = 'exclusive'
SHARED = 'shared'
MODES = (EXCLUSIVE, SHARED)

LEASE_FILE = ('foammesh', 'lease.json')
#: A sidecar ``.lock`` older than this belongs to a process that died while
#: rewriting ``lease.json`` (the rewrite itself takes milliseconds).
STALE_GUARD_SECONDS = 10.0
GUARD_WAIT_SECONDS = 5.0
POLL_SECONDS = 0.05
#: How long a mutation waits for readers (a running check) before it is
#: refused with :class:`CaseBusyError`.
DEFAULT_WAIT_SECONDS = 120.0
#: How often a holder says that it is still at work.
RENEW_SECONDS = 60.0
#: Another computer is waited for no longer than this, and not at all when it
#: gave no sign for :data:`SILENT_SECONDS`: the person is asked instead.
OTHER_COMPUTER_WAIT_SECONDS = 10.0
SILENT_SECONDS = 180.0


class CaseBusyError(RuntimeError):
    """The case is held by another operation that conflicts with this one."""

    code = 'case_busy'

    def __init__(self, message: str, *, holders=(), case_path=None):
        super().__init__(message)
        self.holders = [dict(item) for item in holders]
        self.case_path = str(case_path) if case_path is not None else None

    def to_dict(self) -> dict:
        return {'code': self.code, 'message': str(self),
                'holders': list(self.holders), 'case_path': self.case_path}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')


def _key(case_path) -> str:
    return os.path.normcase(str(Path(case_path).resolve()))


def lease_path(case_path) -> Path:
    return Path(case_path).joinpath(*LEASE_FILE)


@dataclass(frozen=True)
class LeaseHolder:
    token: str
    mode: str
    operation: str
    pid: int
    host: str
    acquired_at: str
    run_id: str | None = None
    #: Plan 50 IP5 (ST-5, DP-6207). When the holding process started
    #: (``psutil.Process.create_time``), so a pid Windows has since given to
    #: another process is not taken for the holder.
    pid_started: float | None = None
    #: When the holder last renewed its entry; ``None`` before the first time.
    seen_at: str | None = None

    def to_dict(self) -> dict:
        return {'token': self.token, 'mode': self.mode, 'operation': self.operation,
                'pid': self.pid, 'host': self.host, 'acquired_at': self.acquired_at,
                'run_id': self.run_id, 'pid_started': self.pid_started,
                'seen_at': self.seen_at}

    @classmethod
    def from_dict(cls, data: dict) -> 'LeaseHolder | None':
        try:
            mode = str(data['mode'])
            if mode not in MODES:
                return None
            started = data.get('pid_started')
            return cls(str(data['token']), mode, str(data.get('operation') or ''),
                       int(data['pid']), str(data.get('host') or ''),
                       str(data.get('acquired_at') or ''), data.get('run_id'),
                       None if started is None else float(started),
                       str(data['seen_at']) if data.get('seen_at') else None)
        except (KeyError, TypeError, ValueError):
            return None


@dataclass
class LeaseGrant:
    """What one acquisition obtained. ``reentrant`` grants release nothing."""

    case_path: str
    mode: str
    operation: str
    token: str
    reentrant: bool = False
    reclaimed: list = field(default_factory=list)

    def to_dict(self) -> dict:
        return {'case_path': self.case_path, 'mode': self.mode,
                'operation': self.operation, 'token': self.token,
                'reentrant': self.reentrant, 'reclaimed': list(self.reclaimed)}


# The in-process registry: case key -> {token: LeaseHolder}.
_REGISTRY: dict[str, dict[str, LeaseHolder]] = {}
_REGISTRY_LOCK = threading.Lock()
# Tokens this logical flow holds: tuple of (case key, token, mode).
_HELD: contextvars.ContextVar[tuple] = contextvars.ContextVar('foammesh_case_lease', default=())


def _host() -> str:
    try:
        return socket.gethostname()
    except OSError:
        return ''


#: Two start times this close are the same process (``probe_writer`` uses
#: the same tolerance for ``host_create_time``).
START_TIME_TOLERANCE_SECONDS = 1.0


def _process_started(pid: int) -> float | None:
    """When process *pid* started, or ``None`` if that cannot be read."""
    try:
        import psutil
        return float(psutil.Process(int(pid)).create_time())
    except Exception:  # noqa: BLE001 - NoSuchProcess, AccessDenied and friends
        return None


_OWN_START: list = []


def _own_start() -> float | None:
    if not _OWN_START:
        _OWN_START.append(_process_started(os.getpid()))
    return _OWN_START[0]


def _elsewhere(host) -> bool:
    """Whether *host* names a computer other than this one."""
    return bool(host) and str(host) != _host()


def on_other_computers(holders) -> list[dict]:
    """Those of *holders* (their dicts) that are on another computer."""
    return [dict(item) for item in holders or ()
            if isinstance(item, dict) and _elsewhere(item.get('host'))]


def _alive(holder: LeaseHolder) -> bool:
    if _elsewhere(holder.host):
        # A holder on another machine (a shared drive) cannot be probed:
        # it is assumed alive rather than reclaimed from under it.
        return True
    if not is_running(holder.pid):
        return False
    if holder.pid_started is None:
        return True
    # Plan 50 IP5 (ST-5, DP-6207). A pid is reused: the process now
    # holding it is the holder only if it started when the holder did.
    started = _process_started(holder.pid)
    if started is None:
        return True
    return abs(started - holder.pid_started) <= START_TIME_TOLERANCE_SECONDS


@contextlib.contextmanager
def _file_guard(path: Path):
    """Serialise rewrites of ``lease.json`` between processes."""
    guard = path.with_name(path.name + '.lock')
    guard.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + GUARD_WAIT_SECONDS
    handle = None
    while handle is None:
        try:
            handle = os.open(str(guard), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                if time.time() - guard.stat().st_mtime > STALE_GUARD_SECONDS:
                    guard.unlink()
                    continue
            except OSError:
                pass
            if time.monotonic() > deadline:
                raise CaseBusyError(
                    f'the case lease file is being rewritten by another process ({guard})')
            time.sleep(0.01)
    try:
        os.write(handle, str(os.getpid()).encode('ascii'))
        yield
    finally:
        os.close(handle)
        with contextlib.suppress(OSError):
            guard.unlink()


def _read_file(path: Path) -> list[LeaseHolder]:
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return []
    except (OSError, ValueError):
        logger.warning('case lease file %s is unreadable; treating it as empty', path)
        return []
    holders = []
    for item in data.get('holders') or ():
        holder = LeaseHolder.from_dict(item) if isinstance(item, dict) else None
        if holder is not None:
            holders.append(holder)
    return holders


def _write_file(path: Path, holders: list[LeaseHolder]) -> None:
    from .run_records import _write_durably
    _write_durably(path, {'version': 1, 'updated_at': _now(),
                          'holders': [holder.to_dict() for holder in holders]})


def _conflicts(mode: str, others: list[LeaseHolder]) -> list[LeaseHolder]:
    if mode == EXCLUSIVE:
        return list(others)
    return [holder for holder in others if holder.mode == EXCLUSIVE]


def _held_in_flow(key: str) -> list[tuple[str, str]]:
    """This flow's still-registered tokens on *key*: [(token, mode)]."""
    live = _REGISTRY.get(key, {})
    return [(token, mode) for held_key, token, mode in _HELD.get()
            if held_key == key and token in live]


def _moment(stamp) -> datetime | None:
    try:
        moment = datetime.fromisoformat(str(stamp).replace('Z', '+00:00'))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone()


def _said(moment: datetime, beside: datetime | None = None) -> str:
    """The time of *moment*, with the day unless that is the one *beside* it."""
    beside = beside or datetime.now().astimezone()
    if moment.date() == beside.date():
        return moment.strftime('%H:%M')
    year = '' if moment.year == datetime.now().year else f' {moment.year}'
    return f'{moment.day} {moment.strftime("%b")}{year} {moment.strftime("%H:%M")}'


def other_computer_text(holder: dict) -> str:
    """``OLD-PC has been working on this case since 26 Dec 14:05, last sign
    of life 14:07``, for a holder on another computer."""
    text = f'{holder.get("host")} has been working on this case'
    since, seen = (_moment(holder.get(name)) for name in ('acquired_at', 'seen_at'))
    if since is not None:
        text += f' since {_said(since)}'
    if seen is not None:
        text += f', last sign of life {_said(seen, since)}'
    return text


def _silent(holder: LeaseHolder) -> bool:
    """Whether a holder on another computer gave no sign for some minutes."""
    seen = _moment(holder.seen_at or holder.acquired_at)
    return (seen is None or abs((datetime.now().astimezone() - seen)
                                .total_seconds()) > SILENT_SECONDS)


def _describe(holders: list[LeaseHolder]) -> str:
    return ', '.join(f'{holder.operation or "an operation"} ({holder.mode}, pid {holder.pid})'
                     for holder in holders)


def _try_acquire(case_path, mode: str, operation: str, run_id: str | None):
    """One attempt. Returns ``(grant, None)`` or ``(None, conflicting holders)``."""
    if mode not in MODES:
        raise ValueError(f'unknown lease mode {mode!r}')
    key = _key(case_path)
    path = lease_path(case_path)
    with _REGISTRY_LOCK:
        mine = _held_in_flow(key)
        if any(held_mode == EXCLUSIVE for _, held_mode in mine) or (
                mine and mode == SHARED):
            return LeaseGrant(str(case_path), mode, operation, mine[0][0], reentrant=True), None
        own_tokens = {token for token, _ in mine}
        local = _REGISTRY.setdefault(key, {})
        reclaimed: list[dict] = []
        durable = True
        granted = None
        try:
            with _file_guard(path):
                stored = _read_file(path)
                foreign = []
                for holder in stored:
                    if holder.pid == os.getpid() and holder.host in ('', _host()):
                        continue  # this process's holders are the registry's
                    if _alive(holder):
                        foreign.append(holder)
                    else:
                        reclaimed.append(holder.to_dict())
                others = [holder for token, holder in local.items() if token not in own_tokens]
                conflicts = _conflicts(mode, others + foreign)
                if conflicts:
                    if reclaimed:
                        with contextlib.suppress(OSError):
                            _write_file(path, list(local.values()) + foreign)
                    return None, conflicts
                granted = LeaseHolder(uuid4().hex, mode, operation, os.getpid(), _host(),
                                      _now(), run_id, _own_start())
                local[granted.token] = granted
                _write_file(path, list(local.values()) + foreign)
        except CaseBusyError:
            raise
        except OSError as error:
            # A read-only or vanished metadata root: the lease still holds
            # inside this process, it just leaves no crash evidence.
            durable = False
            logger.warning('case lease for %s is not durable: %s', case_path, error)
            if granted is None:
                # DP-9476. Not when the write failed: the holder is in the
                # registry by then. A second one was given back alone, and
                # the first held the case until the program was closed.
                conflicts = _conflicts(mode, [
                    entry for token, entry in local.items()
                    if token not in own_tokens])
                if conflicts:
                    return None, conflicts
                granted = LeaseHolder(
                    uuid4().hex, mode, operation, os.getpid(), _host(),
                    _now(), run_id, _own_start())
                local[granted.token] = granted
        if reclaimed:
            logger.warning('reclaimed the case lease from dead holders: %s',
                           _describe([LeaseHolder.from_dict(item) for item in reclaimed]))
        grant = LeaseGrant(str(case_path), mode, operation, granted.token, reclaimed=reclaimed)
        grant.durable = durable  # type: ignore[attr-defined]
        _keep_renewing()
        return grant, None


def _release(case_path, grant: LeaseGrant) -> None:
    if grant.reentrant:
        return
    key = _key(case_path)
    path = lease_path(case_path)
    with _REGISTRY_LOCK:
        local = _REGISTRY.get(key, {})
        local.pop(grant.token, None)
        if not local:
            _REGISTRY.pop(key, None)
        try:
            with _file_guard(path):
                stored = [holder for holder in _read_file(path) if holder.token != grant.token]
                if stored or path.exists():
                    _write_file(path, stored)
        except (OSError, CaseBusyError) as error:
            logger.warning('could not release the durable case lease for %s: %s',
                           case_path, error)


_RENEWER: list[threading.Thread] = []


def _keep_renewing() -> None:
    """Start the thread that renews what this process holds, if none runs.
    The caller has the registry's lock."""
    if not _RENEWER:
        _RENEWER.append(threading.Thread(
            target=_renewing, name='foammesh-case-lease', daemon=True))
        _RENEWER[0].start()


def _renewing() -> None:
    while True:
        time.sleep(RENEW_SECONDS)
        with _REGISTRY_LOCK:
            if not _REGISTRY:
                _RENEWER.clear()
                return
            cases = list(_REGISTRY)
        for case in cases:
            renew(case)


def renew(case_path) -> None:
    """Write down that this process's holders of the case are still at work.

    Only for an entry that is still in the file: one another computer has
    taken over is not put back.
    """
    path = lease_path(case_path)
    with _REGISTRY_LOCK:
        local = _REGISTRY.get(_key(case_path), {})
        if not local:
            return
        try:
            with _file_guard(path):
                stored = _read_file(path)
                if any(holder.token in local for holder in stored):
                    now = _now()
                    _write_file(path, [
                        replace(holder, seen_at=now)
                        if holder.token in local else holder
                        for holder in stored])
        except (OSError, CaseBusyError) as error:
            logger.debug('the case lease of %s was not renewed: %s',
                         case_path, error)


def _busy(case_path, mode: str, operation: str, conflicts) -> CaseBusyError:
    far = on_other_computers(holder.to_dict() for holder in conflicts)
    if far:
        # DP-9518. This gave an operation and a process number, and nothing
        # on this computer could be waited for or stopped.
        return CaseBusyError(
            f'The computer {other_computer_text(far[0])}. If it no longer '
            'is, take the case over, then try again.',
            holders=[holder.to_dict() for holder in conflicts],
            case_path=case_path)
    return CaseBusyError(
        f'{operation or "This operation"} cannot {"change" if mode == EXCLUSIVE else "read"} '
        f'the case while {_describe(conflicts)} holds it. Wait for it to finish or stop it, '
        'then try again.',
        holders=[holder.to_dict() for holder in conflicts], case_path=case_path)


@contextlib.contextmanager
def hold(case_path, mode: str, operation: str, *, run_id: str | None = None):
    """Acquire now or raise :class:`CaseBusyError`; release on exit."""
    grant, conflicts = _try_acquire(case_path, mode, operation, run_id)
    if grant is None:
        raise _busy(case_path, mode, operation, conflicts)
    token = _HELD.set(_HELD.get() + ((_key(case_path), grant.token, mode),)) \
        if not grant.reentrant else None
    try:
        yield grant
    finally:
        if token is not None:
            _HELD.reset(token)
        _release(case_path, grant)


async def _whole(function, *args):
    """``(result, cancel)`` of *function* in a thread, waited for to its end.

    DP-8984. A cancel does not stop a thread. One that came while the lease
    was being taken left it held with nobody to give it back, and nothing
    could change the case until the program was started again. The caller
    raises *cancel* once it has seen to the result.
    """
    work = asyncio.ensure_future(asyncio.to_thread(function, *args))
    cancel = None
    while not work.done():
        try:
            await asyncio.wait([work])
        except asyncio.CancelledError as error:
            cancel = error
    return work.result(), cancel


@contextlib.asynccontextmanager
async def acquire(case_path, mode: str, operation: str, *, run_id: str | None = None,
                  timeout: float | None = DEFAULT_WAIT_SECONDS):
    """Wait (without blocking the loop) for the lease; release on exit.

    ``timeout=0`` refuses at once; ``None`` waits indefinitely.
    """
    began = time.monotonic()
    deadline = None if timeout is None else began + max(0.0, timeout)
    while True:
        (grant, conflicts), cancel = await _whole(
            _try_acquire, case_path, mode, operation, run_id)
        if cancel is not None:
            if grant is not None:
                await _whole(_release, case_path, grant)
            raise cancel
        if grant is not None:
            break
        if deadline is not None:
            far = [holder for holder in conflicts if _elsewhere(holder.host)]
            if far:
                deadline = (0.0 if all(map(_silent, far)) else min(
                    deadline, began + OTHER_COMPUTER_WAIT_SECONDS))
        if deadline is not None and time.monotonic() >= deadline:
            raise _busy(case_path, mode, operation, conflicts)
        await asyncio.sleep(POLL_SECONDS)
    token = _HELD.set(_HELD.get() + ((_key(case_path), grant.token, mode),)) \
        if not grant.reentrant else None
    try:
        yield grant
    finally:
        if token is not None:
            _HELD.reset(token)
        _done, cancel = await _whole(_release, case_path, grant)
        if cancel is not None:
            raise cancel


def holders(case_path, *, include_own_flow: bool = True) -> list[dict]:
    """Every live holder of *case_path*, in this process and in others."""
    key = _key(case_path)
    with _REGISTRY_LOCK:
        own = {token for token, _ in _held_in_flow(key)}
        local = [holder for token, holder in _REGISTRY.get(key, {}).items()
                 if include_own_flow or token not in own]
    foreign = [holder for holder in _read_file(lease_path(case_path))
               if not (holder.pid == os.getpid() and holder.host in ('', _host()))
               and _alive(holder)]
    return [holder.to_dict() for holder in local + foreign]


def reclaim(case_path) -> list[dict]:
    """Drop the durable holders whose process is dead; return them."""
    path = lease_path(case_path)
    if not path.exists():
        return []
    key = _key(case_path)
    with _REGISTRY_LOCK:
        local = _REGISTRY.get(key, {})
        with _file_guard(path):
            kept, dropped = [], []
            for holder in _read_file(path):
                own = holder.pid == os.getpid() and holder.host in ('', _host())
                if own and holder.token not in local:
                    dropped.append(holder.to_dict())
                elif own or _alive(holder):
                    kept.append(holder)
                else:
                    dropped.append(holder.to_dict())
            if dropped:
                _write_file(path, kept)
    return dropped


def take_over(case_path) -> list[dict]:
    """Drop the holders on other computers; return them.

    For a case whose other computer crashed, was renamed, or worked on
    another copy of it. Only a person can know that, so nothing calls this
    without having been told to.
    """
    path = lease_path(case_path)
    if not path.exists():
        return []
    with _REGISTRY_LOCK, _file_guard(path):
        stored = _read_file(path)
        kept = [holder for holder in stored if not _elsewhere(holder.host)]
        dropped = [holder.to_dict() for holder in stored
                   if _elsewhere(holder.host)]
        if dropped:
            _write_file(path, kept)
    if dropped:
        logger.warning('the case %s was taken over from %s', case_path,
                       ', '.join(str(item['host']) for item in dropped))
    return dropped


def held_by_current_flow(case_path, mode: str | None = None) -> bool:
    key = _key(case_path)
    with _REGISTRY_LOCK:
        return any(mode is None or held_mode == mode for _, held_mode in _held_in_flow(key))
