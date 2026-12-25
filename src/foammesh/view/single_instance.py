"""A running FoamMesh window takes the FoamCAD models later starts are given.

``FoamMesh.exe --import <file>`` is how FoamCAD, and Windows' "Open with",
hand FoamMesh a FoamCAD model (``.foamcad``). When a FoamMesh window is
already running, the new process does not open a second one: it sends the
path to the running window, waits for its short answer and exits. The window
loads the file at once, with nothing asked. When no window answers, the
process starts as usual and its own window loads the file.

DP-6970. A double-click on a ``.foammesh`` (``FoamMesh.exe "<file>"``) is
handed over the same way, as an *open*: the running window opens the project
file, or loads the hand-off's mesh into its case. FoamMesh started any other
way opens another window, as it always has.

The windows listen on a ``QLocalServer`` (a named pipe on Windows, a socket
file elsewhere) that only the same user can connect to. Its name is made
from the user and a random value kept in the user's settings folder, so it is
one name per user and another user of the machine cannot work it out.

What is sent is one line of JSON, ``{"import": "<absolute path>"}`` or
``{"open": "<absolute path>"}``, and the answer is the line ``ok``. A window
that does not take opens (an older build) does not answer one, and the start
then opens its own window.

DP-7442. A start with ``--api-attach`` or ``--project-folder`` hands nothing
over either: the program that made it wants a window, and an API, of its own.

DP-7395. In a tab of Erevnaa.AI a start gives its file to no other window and
the window takes no file here: the host has chosen the window, and a start
that ends closes its tab.
"""
from __future__ import annotations

import json
import logging
import sys
from pathlib import Path

from PySide6.QtCore import QObject, QTimer
from PySide6.QtNetwork import QLocalServer, QLocalSocket

# The name is made, and its random value kept, outside the view layer.
from foammesh.support import hosting
from foammesh.support.instance_name import (  # noqa: F401
    NAME_FILE, PROTOCOL, server_name, settings_directory)

logger = logging.getLogger(__name__)

ACKNOWLEDGED = b'ok\n'
#: A window that is there answers a connection at once; one whose GUI thread
#: is busy (drawing a large mesh) may take seconds to read what was sent.
CONNECT_TIMEOUT_MS = 500
REPLY_TIMEOUT_MS = 10000
#: A path is short; anything longer than this is not a request.
MAX_REQUEST_BYTES = 64 * 1024


#: What a request asks: load a FoamCAD model (``--import``), or open a
#: ``.foammesh`` (a double-click, DP-6970).
IMPORT = 'import'
OPEN = 'open'
KINDS = (IMPORT, OPEN)


def encode_request(path, kind: str = IMPORT) -> bytes:
    """The line a process sends to have *path* loaded (or opened)."""
    if kind not in KINDS:
        raise ValueError(f'unknown request kind {kind!r}')
    return json.dumps({kind: str(path)}).encode('utf-8') + b'\n'


def decode_any_request(line: bytes) -> tuple[str, Path]:
    """``(kind, path)`` of a request line. ``ValueError`` when it is not one."""
    try:
        request = json.loads(bytes(line).decode('utf-8'))
    except (UnicodeDecodeError, ValueError):
        raise ValueError('the request is not a line of JSON') from None
    if not isinstance(request, dict):
        raise ValueError('the request names no file')
    kinds = [kind for kind in KINDS if kind in request]
    if len(kinds) != 1:
        raise ValueError('the request names no file')
    kind = kinds[0]
    value = request[kind]
    if not isinstance(value, str) or not value.strip():
        raise ValueError('the request names no file')
    path = Path(value)
    if not path.is_absolute():
        raise ValueError('the request does not give an absolute path')
    return kind, path


def decode_request(line: bytes) -> Path:
    """The path an ``import`` request line names. ``ValueError`` when it is
    not one (an ``open`` request included)."""
    kind, path = decode_any_request(line)
    if kind != IMPORT:
        raise ValueError('the request is not an import')
    return path


def _let_the_window_come_forward() -> None:
    """Windows only lets the foreground process hand the foreground on.

    The process FoamCAD (or the shell) just started is that process; the
    window it hands its file to is not, and would only flash on the taskbar.
    """
    if sys.platform != 'win32':
        return
    try:
        import ctypes
        ctypes.windll.user32.AllowSetForegroundWindow(-1)   # ASFW_ANY
    except Exception:                                       # noqa: BLE001
        pass


def _connect(name: str, timeout_ms: int) -> QLocalSocket | None:
    socket = QLocalSocket()
    socket.connectToServer(name)
    if socket.waitForConnected(timeout_ms):
        return socket
    socket.abort()
    return None


def answers(name: str, timeout_ms: int = CONNECT_TIMEOUT_MS) -> bool:
    """Whether a window is listening on *name* now."""
    socket = _connect(name, timeout_ms)
    if socket is None:
        return False
    socket.disconnectFromServer()
    return True


def forward(path, name: str | None = None, *, kind: str = IMPORT,
            connect_timeout_ms: int = CONNECT_TIMEOUT_MS,
            reply_timeout_ms: int = REPLY_TIMEOUT_MS) -> bool:
    """Hand *path* to the running window. True when it took it.

    *kind* is :data:`IMPORT` (``--import``, a FoamCAD model) or :data:`OPEN`
    (a ``.foammesh`` given as the case, DP-6970).

    False when no window is listening, or the one that is did not answer in
    time; the caller then starts as usual and loads the file itself. Needs no
    ``QApplication``: it is called before one is made.
    """
    if hosting.in_a_tab_of_its_own():
        return False
    name = name or server_name()
    socket = _connect(name, connect_timeout_ms)
    if socket is None:
        return False
    try:
        _let_the_window_come_forward()
        socket.write(encode_request(Path(path).absolute(), kind))
        if not socket.waitForBytesWritten(reply_timeout_ms):
            return False
        reply = b''
        while b'\n' not in reply:
            if not socket.waitForReadyRead(reply_timeout_ms):
                break
            reply += bytes(socket.readAll())
        return reply.startswith(ACKNOWLEDGED)
    finally:
        socket.disconnectFromServer()


class ImportServer(QObject):
    """Takes the paths other FoamMesh processes send and gives each to *callback*.

    ``callback(path)`` runs on the GUI thread, after the sender has been
    answered, so a load that takes long never keeps the sender waiting.
    ``openCallback(path)`` takes the ``.foammesh`` files later starts open
    (DP-6970); without one, an open request is not answered and the sender
    opens its own window.
    """

    def __init__(self, callback, name: str | None = None, parent=None, *,
                 openCallback=None):
        super().__init__(parent)
        self._callback = callback
        self._openCallback = openCallback
        self._name = name or server_name()
        self._pending: dict[QLocalSocket, bytes] = {}
        self._server = QLocalServer(self)
        # Only the user who started this window can connect.
        self._server.setSocketOptions(
            QLocalServer.SocketOption.UserAccessOption)
        self._server.newConnection.connect(self._accept)

    @property
    def name(self) -> str:
        return self._name

    def isListening(self) -> bool:
        return self._server.isListening()

    def listen(self) -> bool:
        """Start taking paths. False when another window already does.

        The first window to start is the one that takes them. A name left
        behind by a process that died (a socket file, outside Windows) is
        removed first: nothing answers on it.
        """
        if self._server.isListening():
            return True
        if hosting.in_a_tab_of_its_own():
            return False
        if answers(self._name):
            return False
        QLocalServer.removeServer(self._name)
        if not self._server.listen(self._name):
            logger.warning('This window cannot take files from other FoamMesh '
                           'starts: %s', self._server.errorString())
            return False
        return True

    def close(self) -> None:
        self._server.close()
        for socket in list(self._pending):
            socket.abort()
        self._pending.clear()

    def _accept(self) -> None:
        while self._server.hasPendingConnections():
            socket = self._server.nextPendingConnection()
            self._pending[socket] = b''
            socket.readyRead.connect(lambda s=socket: self._read(s))
            socket.disconnected.connect(lambda s=socket: self._drop(s))
            if socket.bytesAvailable():
                self._read(socket)

    def _drop(self, socket) -> None:
        if self._pending.pop(socket, None) is not None:
            socket.deleteLater()

    def _read(self, socket) -> None:
        if socket not in self._pending:
            return
        data = self._pending[socket] + bytes(socket.readAll())
        if b'\n' not in data:
            if len(data) > MAX_REQUEST_BYTES:
                socket.abort()
                self._drop(socket)
            else:
                self._pending[socket] = data
            return
        del self._pending[socket]
        try:
            kind, path = decode_any_request(data.split(b'\n', 1)[0])
            callback = (self._callback if kind == IMPORT
                        else self._openCallback)
            if callback is None:
                raise ValueError('this window does not take opens')
        except ValueError as error:
            logger.warning('A request from another FoamMesh start was not '
                           'understood: %s', error)
            socket.abort()
            socket.deleteLater()
            return
        socket.write(ACKNOWLEDGED)
        socket.flush()
        socket.disconnectFromServer()
        socket.deleteLater()
        # After the answer is on its way, and out of this socket's slot.
        QTimer.singleShot(0, lambda: callback(path))
