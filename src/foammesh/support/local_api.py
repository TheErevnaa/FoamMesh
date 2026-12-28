"""Plan 46: the local API -- a program on this PC works on the open case.

Off unless asked for, in one of two ways:

* ``--api-attach`` on the command line, for this run only. A program that
  starts FoamMesh itself passes it, and nothing is stored.
* Settings > Preferences > Connections, stored, off by default.

When it is on, the window serves the ``/api/v1`` routes over the case that is
open in it (``DesktopHost``): 127.0.0.1 only, a random port, a fresh random
token for every run, and case create/open/close turned off, so a client can
never put another case in the person's window. The endpoint and the token go
into a discovery file only this user can read. The status bar shows while it
is on, and a click there turns it off.

Command line::

    FoamMesh.exe [case] --api-attach [--api-discovery FILE] [--api-allow-root DIR]...

``--api-discovery`` and ``--api-allow-root`` mean nothing without
``--api-attach``. With no ``--api-discovery`` the file is
``~/.FoamMesh/local-api.json``. A file left behind by a process that died
names that process's pid and a token nobody serves any more, and the next
start overwrites it.

DP-7398. That one file names the window that started last. Every window also
has its own, ``~/.FoamMesh/local-api/<pid>.json``, with the same content; it
goes when the window closes, and the next start clears those of dead ones.

Plan 57. ``--project-folder DIR`` names the project folder of the program that
starts FoamMesh: cases are proposed and saved there, in ``DIR/FoamMesh``. A
program that starts FoamMesh with ``--api-attach`` inside its project folder
(its current directory) and names no file gets the same.
"""
from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

ATTACH_FLAG = '--api-attach'
DISCOVERY_FLAG = '--api-discovery'
ALLOW_ROOT_FLAG = '--api-allow-root'
PROJECT_FLAG = '--project-folder'
DISCOVERY_NAME = 'local-api.json'
WINDOWS_FOLDER = 'local-api'


@dataclass(frozen=True)
class Request:
    """What the command line asked for."""

    attach: bool = False
    discovery_path: Path | None = None
    allowed_roots: tuple[Path, ...] = ()
    project_folder: Path | None = None


def parse_arguments(arguments: Sequence[str]) -> tuple[Request, list[str]]:
    """Take the ``--api-*`` options out of ``arguments``.

    Returns the request and the arguments that are left, in order, so the
    case path is found whether it comes before or after the options. Raises
    ``ValueError`` for an option that is missing its path.
    """
    rest: list[str] = []
    attach = False
    discovery: Path | None = None
    roots: list[Path] = []
    project: Path | None = None
    items = list(arguments)
    index = 0
    while index < len(items):
        item = items[index]
        name, equals, inline = item.partition('=')
        if item == ATTACH_FLAG:
            attach = True
        elif name in (DISCOVERY_FLAG, ALLOW_ROOT_FLAG, PROJECT_FLAG):
            if equals:
                value = inline
            elif index + 1 < len(items):
                index += 1
                value = items[index]
            else:
                value = ''
            if not value:
                raise ValueError(f'{name} needs a path')
            path = Path(value).expanduser()
            if name == DISCOVERY_FLAG:
                discovery = path
            elif name == PROJECT_FLAG:
                project = path
            else:
                roots.append(path)
        else:
            rest.append(item)
        index += 1
    return Request(attach, discovery, tuple(roots), project), rest


def started_by_a_program(arguments: Sequence[str]) -> bool:
    """Whether these arguments hold one of the options above. A person's double
    click never does; a program that gives one wants a window of its own."""
    return any(item.partition('=')[0] in (
        ATTACH_FLAG, DISCOVERY_FLAG, ALLOW_ROOT_FLAG, PROJECT_FLAG)
        for item in arguments)


def project_folder_of_start(request: Request, named_a_file: bool,
                            current: Path | None = None,
                            program: Path | None = None) -> Path | None:
    """Plan 57. The project folder this start works in, or None.

    ``--project-folder``; else, for a program that attached and named no
    file, the directory it started FoamMesh in -- unless that is where
    FoamMesh itself or Windows lives, or the home folder, which say nothing.
    A folder that is not there is no project folder.
    """
    import os
    import sys
    chosen = request.project_folder
    if chosen is None:
        if not request.attach or named_a_file:
            return None
        chosen = Path.cwd() if current is None else Path(current)
        program = (Path(sys.executable).parent if program is None
                   else Path(program))
        apart = [program, Path(os.environ.get('SystemRoot') or program)]
        here = chosen.resolve()
        if here == Path.home().resolve() or here.parent == here or any(
                here == place.resolve() or place.resolve() in here.parents
                for place in apart):
            return None
    try:
        return chosen.resolve() if chosen.is_dir() else None
    except OSError:
        return None


def default_discovery_path(settings) -> Path:
    return Path(settings.settingsPath()) / DISCOVERY_NAME


def window_discovery_folder(settings) -> Path:
    return Path(settings.settingsPath()) / WINDOWS_FOLDER


def _clear_dead_windows(folder: Path) -> None:
    from foammesh.core.case.locking import _pid_alive
    for path in folder.glob('*.json'):
        if path.stem.isdecimal() and not _pid_alive(int(path.stem)):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                logger.debug('could not remove %s', path, exc_info=True)


class Starting:
    """DP-9459. What the window is doing before it can serve an operation.

    The API listens as soon as the window exists. ``/health`` answers from
    here, and a call that needs the window waits for :meth:`over`.
    """

    def __init__(self, doing: str = 'Starting: showing the window'):
        self._over = asyncio.Event()
        self._doing = doing

    @property
    def ready(self) -> bool:
        return self._over.is_set()

    @property
    def doing(self) -> str:
        return '' if self.ready else self._doing

    def say(self, doing: str) -> None:
        self._doing = doing

    def done(self) -> None:
        self._over.set()

    async def over(self) -> None:
        await self._over.wait()


def _load_server() -> None:
    """The modules the API is served with, off the thread that draws."""
    import uvicorn                                          # noqa: F401

    import foammesh.api.v1                                  # noqa: F401
    import foammesh.core.facade.desktop_host                # noqa: F401
    import foammesh.support.client_trust                    # noqa: F401


class LocalApi:
    """Starts and stops the loopback host over the window's facade."""

    def __init__(self, facade, *, discovery_path: Path,
                 allowed_roots: Sequence[Path] = (), client_trust=None,
                 windows_folder: Path | None = None):
        self._facade = facade
        #: Who may drive the API; None means the Erevnaa key a stock build trusts.
        self._client_trust = client_trust
        self.discovery_path = Path(discovery_path)
        #: This window's own discovery file (DP-7398).
        self.window_discovery_path = (
            None if windows_folder is None
            else Path(windows_folder) / f'{os.getpid()}.json')
        self.allowed_roots = tuple(Path(root) for root in allowed_roots)
        self._host = None
        #: DP-7443. Turning on and off happen one after the other, in the
        #: order asked. Never held while an old host ends its last requests.
        self._switching = asyncio.Lock()
        self._listeners: list[Callable[[], None]] = []
        #: DP-9459. Set while the window starts; None is a window that is up.
        self.starting: Starting | None = None
        #: Why the last start failed, for the person (empty when it did not).
        self.problem = ''

    @property
    def active(self) -> bool:
        return self._host is not None

    @property
    def endpoint(self) -> str | None:
        return None if self._host is None else self._host.endpoint

    def subscribe(self, listener: Callable[[], None]) -> Callable[[], None]:
        self._listeners.append(listener)
        return lambda: self._listeners.remove(listener) if listener in self._listeners else None

    def _changed(self) -> None:
        for listener in list(self._listeners):
            try:
                listener()
            except Exception:                               # noqa: BLE001
                logger.debug('local API listener failed', exc_info=True)

    async def start(self) -> bool:
        """Serve; False (and ``problem`` says why) when it cannot."""
        async with self._switching:
            return await self._start()

    async def _start(self) -> bool:
        if self._host is not None:
            return True
        try:
            await asyncio.to_thread(_load_server)
        except Exception:                                   # noqa: BLE001
            logger.debug('the API modules did not load', exc_info=True)
        from foammesh.core.facade.desktop_host import DesktopHost
        from foammesh.support.client_trust import ClientTrust
        # The discovery token only buys the signed handshake (client_trust).
        host = DesktopHost(self._facade, enabled=True,
                           allowed_case_roots=self.allowed_roots,
                           discovery_path=self.discovery_path,
                           window_discovery_path=self.window_discovery_path,
                           starting=self.starting,
                           client_trust=self._client_trust or ClientTrust.erevnaa())
        try:
            if self.window_discovery_path is not None:
                _clear_dead_windows(self.window_discovery_path.parent)
            await host.start()
        except Exception as error:                          # noqa: BLE001
            self.problem = str(error) or type(error).__name__
            logger.warning('The local API could not start: %s', self.problem)
            self._changed()
            return False
        self.problem = ''
        self._host = host
        logger.info('Local API on %s (discovery file %s)', host.endpoint,
                    self.discovery_path)
        self._changed()
        return True

    async def stop(self) -> None:
        """Off at once: no program finds it any more and the window says so.
        Returns when the requests it was answering have ended (DP-7443); it
        can be turned on again before that."""
        async with self._switching:
            self.remove_discovery_file()
            host, self._host = self._host, None
            if host is None:
                return
            self._changed()
        await host.stop()
        logger.info('Local API stopped')

    def remove_discovery_file(self) -> None:
        """Take this window's discovery files away (at exit too, when there is
        no event loop left to stop the host on)."""
        if self._host is None:
            return
        from foammesh.core.facade.desktop_host import remove_own_discovery
        for path in (self.discovery_path, self.window_discovery_path):
            if path is None:
                continue
            try:
                remove_own_discovery(path, self._host.token)
            except OSError:
                logger.debug('could not remove %s', path, exc_info=True)


#: The window's local API, once main() has made one.
_current: LocalApi | None = None


def current() -> LocalApi | None:
    return _current


def install(facade, settings, request: Request) -> LocalApi:
    """Make the window's controller. Starting it is ``should_start``'s call."""
    global _current
    discovery = request.discovery_path or default_discovery_path(settings)
    _current = LocalApi(facade, discovery_path=discovery,
                        allowed_roots=request.allowed_roots,
                        windows_folder=window_discovery_folder(settings))
    return _current


def should_start(settings, request: Request) -> bool:
    if request.attach:
        return True
    getter = getattr(settings, 'getLocalApiEnabled', None)
    return bool(getter()) if callable(getter) else False
