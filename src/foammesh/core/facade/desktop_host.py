"""Optional loopback transport attached to the in-process desktop facade.

The host is deliberately small in AF1: it exposes snapshots, typed commands,
and retained events.  It never creates or opens a second project session.
"""
from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import secrets
from dataclasses import dataclass, field
from pathlib import Path

from foammesh.support.utils import replace_retrying
from .errors import SecurityPolicyError
from .facade import FoamMeshFacade


def _is_loopback(host: str) -> bool:
    if host.lower() == 'localhost':
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def remove_own_discovery(path, token) -> None:
    """Take the discovery file at *path* away, unless another window has
    written its own there since (DP-7398), or this one has for a newer host
    (DP-7443): only the file that names *token* goes."""
    path = Path(path)
    try:
        said = json.loads(path.read_text(encoding='utf-8'))
        if isinstance(said, dict) and (
                said.get('pid') not in (None, os.getpid())
                or said.get('token') not in (None, token)):
            return
    except ValueError:
        pass
    except FileNotFoundError:
        return
    path.unlink(missing_ok=True)


@dataclass
class DesktopHost:
    facade: FoamMeshFacade
    host: str = '127.0.0.1'
    port: int = 0
    enabled: bool = False
    allowed_case_roots: tuple[Path, ...] = field(default_factory=tuple)
    token: str = field(default_factory=lambda: secrets.token_urlsafe(32))
    actor_id: str = field(default_factory=lambda: f'desktop-api-{secrets.token_hex(6)}')
    discovery_path: Path | str | None = None
    #: The same content in a file only this window writes (DP-7398).
    window_discovery_path: Path | str | None = None
    #: ``foammesh.support.client_trust.ClientTrust``: with one, the token
    #: buys only the signed handshake.
    client_trust: object = None
    #: ``foammesh.support.local_api.Starting`` while the window starts.
    starting: object = None

    def __post_init__(self) -> None:
        if not _is_loopback(self.host):
            raise SecurityPolicyError('AF1 desktop transport must bind to loopback', details={
                'host': self.host,
            })
        self.allowed_case_roots = tuple(Path(root).resolve() for root in self.allowed_case_roots)
        self._server = None
        self._serve_task: asyncio.Task | None = None

    def case_allowed(self, path: str | Path) -> bool:
        candidate = Path(path).resolve()
        return not self.allowed_case_roots or any(
            candidate == root or root in candidate.parents for root in self.allowed_case_roots)

    def build_app(self):
        """The desktop loopback transport is the versioned facade app with case
        lifecycle disabled — a client attaches to the foreground session and can
        never create, open, or close the desktop's case (§9)."""
        try:
            from foammesh.api.v1 import create_facade_app
        except ImportError as error:  # pragma: no cover - depends on optional api extra
            raise RuntimeError('desktop API requires the FoamMesh api dependencies') from error
        return create_facade_app(
            self.facade, token=self.token, allowed_case_roots=self.allowed_case_roots,
            actor_id=self.actor_id, lifecycle=False, title='FoamMesh desktop facade',
            client_trust=self.client_trust, starting=self.starting)

    @property
    def bound_port(self) -> int | None:
        """Actual serving port once started (differs from `port` when 0)."""
        if self._server is None or not self._server.started:
            return None
        servers = getattr(self._server, 'servers', None) or []
        for server in servers:
            for socket_object in server.sockets or []:
                return socket_object.getsockname()[1]
        return None

    @property
    def endpoint(self) -> str | None:
        port = self.bound_port
        return None if port is None else f'http://{self.host}:{port}'

    async def start(self) -> None:
        if not self.enabled:
            raise RuntimeError('desktop transport is disabled')
        if self._serve_task is not None:
            return
        try:
            import uvicorn
        except ImportError as error:  # pragma: no cover
            raise RuntimeError('desktop API requires the FoamMesh api dependencies') from error
        # DP-6495. uvicorn's default log_config runs logging.config.dictConfig,
        # which closes every handler that exists -- the application log
        # (foammesh.log) and the console stream among them -- so nothing was
        # logged for the rest of a session with the local API on. Without a
        # log_config uvicorn only sets its own loggers' level.
        self._server = uvicorn.Server(uvicorn.Config(
            self.build_app(), host=self.host, port=self.port, loop='asyncio', log_level='warning',
            log_config=None))
        self._serve_task = asyncio.create_task(self._server.serve(), name='foammesh-desktop-api')
        while not self._server.started:
            if self._serve_task.done():
                self._serve_task.result()
                raise RuntimeError('desktop API server exited during startup')
            await asyncio.sleep(0.01)
        self._write_discovery_file()

    async def stop(self) -> None:
        if self._serve_task is None:
            return
        # Told to end first: a file that cannot be removed never keeps it on.
        self._server.should_exit = True
        try:
            self._remove_discovery_file()
        finally:
            await self._serve_task
            self._serve_task = None
            self._server = None

    def _write_discovery_file(self) -> None:
        """Publish the endpoint through a user-restricted discovery file (§9),
        and one for this window alone (DP-7398)."""
        for path in (self.discovery_path, self.window_discovery_path):
            if path is not None:
                self._write_discovery(Path(path))

    def _write_discovery(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {'endpoint': self.endpoint, 'token': self.token, 'pid': os.getpid()}
        # Two windows may start in the same second.
        temporary = path.with_name(f'{path.stem}.{os.getpid()}.tmp')
        try:
            descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(descriptor, 'w', encoding='utf-8') as handle:
                handle.write(json.dumps(payload, indent=2, sort_keys=True) + '\n')
            replace_retrying(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)

    def _remove_discovery_file(self) -> None:
        for path in (self.discovery_path, self.window_discovery_path):
            if path is not None:
                remove_own_discovery(path, self.token)
