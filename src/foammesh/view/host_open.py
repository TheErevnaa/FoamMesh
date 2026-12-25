"""A FoamMesh window shown in a tab of Erevnaa.AI takes the files it is sent.

DP-7396. Erevnaa.AI gives every tab a folder of its own (``EREVNAA_TAB_DIR``)
and writes a request into its ``open`` folder to have a file opened in the
window of that tab::

    <id>.request.json  {"version": 1, "id": "<id>", "action": "open",
                        "file": "<absolute path>"}

``open`` opens a ``.foammesh``; ``import`` loads a ``.foamcad``. The window
answers with ``<id>.answer.json``: ``ok`` once it has taken the request, or a
code and one sentence. What follows is what a file handed over by a later
start does (:mod:`foammesh.view.single_instance`), the window's own question
about unsaved work included. A run is never stopped for a request.

Without the variable nothing here runs. The folder is read and written on a
thread of its own, so a slow disk never holds the window; the thread ends
with the window, or when the folder is gone.
"""
from __future__ import annotations

from concurrent.futures import Future, TimeoutError as NoAnswer
from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path
import re
import threading
import weakref

from PySide6.QtCore import QCoreApplication, QObject, Signal
from PySide6.QtWidgets import QApplication

from foammesh.support import tab_state
from foammesh.view.main_window import case_coming

logger = logging.getLogger(__name__)

TAB_DIR = 'EREVNAA_TAB_DIR'
VERSION = 1

#: The folder is looked at this often (the host counts on every 2 s) and a
#: request is answered within 10 s, whatever the window is doing.
LOOK_EVERY_S = 1.0
WINDOW_ANSWERS_WITHIN_S = 7.0

MAX_REQUEST_BYTES = 64 * 1024
_ID = re.compile(r'^[0-9A-Za-z-]{1,64}$')
_REQUEST = '.request.json'
_ANSWER = '.answer.json'

OPEN = 'open'
IMPORT = 'import'
_SUFFIX = {OPEN: '.foammesh', IMPORT: '.foamcad'}


def tr(text: str) -> str:
    return QCoreApplication.translate('HostOpen', text)


class Refused(Exception):
    """Why a request is not taken: the code of the answer, and a sentence."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


@dataclass(frozen=True)
class Request:
    action: str
    file: Path


def read_request(data: bytes, request_id: str) -> Request:
    """The request in *data*, its file looked at; :class:`Refused` when it is
    not one, or names a file this window does not take."""
    try:
        body = json.loads(data.decode('utf-8-sig'))
    except (UnicodeDecodeError, ValueError):
        body = None
    if (not isinstance(body, dict) or body.get('version') != VERSION
            or body.get('id', request_id) != request_id
            or body.get('action') not in _SUFFIX):
        raise Refused('failed', tr('FoamMesh did not understand the request.'))
    action, name = body['action'], body.get('file')
    if not isinstance(name, str) or not Path(name).is_absolute():
        raise Refused('file_refused', tr(
            'The request does not name a file with its full path.'))
    path = Path(name)
    if path.suffix.lower() != _SUFFIX[action]:
        raise Refused('file_refused', (
            tr('{0} is not a FoamMesh project file (.foammesh).')
            if action == OPEN else
            tr('{0} is not a FoamCAD model (.foamcad).')).format(path.name))
    try:
        with open(path, 'rb') as stream:
            stream.read(1)
    except OSError as error:
        raise Refused('file_refused', tr('{0} cannot be read: {1}.').format(
            path.name, error.strerror or error)) from error
    if action == OPEN:
        from foammesh.core.case import project_files
        target = project_files.classify_open_target(path)
        if target.kind not in ('project_file', 'handoff'):
            raise Refused('file_refused', target.refusal)
        # DP-8721. Said here, not only in the window; the file this window
        # has open itself is read again.
        from foammesh.core.case import project_file
        if (target.kind == 'project_file'
                and project_files.session_of_file(path) is None
                and project_file.lock_owner(path) is not None):
            raise Refused('failed', tr(
                '{0} is already open in another FoamMesh window. Close it '
                'there first.').format(path.name))
    return Request(action, path)


class HostOpenRequests(QObject):
    """Takes the requests written into *folder* and gives their files to
    *window*, through the doors a later start's file comes in by."""

    #: ``(request, future)`` to the GUI thread: may the window take it?
    _asked = Signal(object, object)
    #: The answer is written: *request* is opened now.
    _taken = Signal(object)

    def __init__(self, window, folder, parent=None):
        super().__init__(parent)
        self._window = weakref.ref(window)
        self._folder = Path(folder) / 'open'
        self._opening = None
        self._done: set[str] = set()
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._watch, name='foammesh-host-open', daemon=True)
        self._asked.connect(self._decide)
        self._taken.connect(self._openIt)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def isWatching(self) -> bool:
        return self._thread.is_alive()

    # -- the window (GUI thread) ----------------------------------------- #
    def _decide(self, _request, answer) -> None:
        if not answer.set_running_or_notify_cancel():
            return                              # answered without the window
        try:
            answer.set_result(self._refusal())
        except Exception as error:              # noqa: BLE001 - told the host
            answer.set_exception(error)

    def _refusal(self) -> Refused | None:
        from foammesh.core.shell.action_policy import JobState
        window = self._window()
        if window is None or self._stop.is_set():
            return Refused('failed', tr('This FoamMesh window is closing.'))
        if window._menuJobState() is not JobState.IDLE:
            return Refused('busy', tr(
                'FoamMesh is working on a mesh. Try again when it is done.'))
        starting = window.__dict__.get('_startupOpening')
        if (self._opening is not None and not self._opening.done()
                # DP-8547. The case of the start is waited for.
                or case_coming.under_way(window) is not None and (
                    starting is None or starting.done())):
            return Refused('busy', tr(
                'FoamMesh is still opening another file.'))
        # DP-8721. A question on screen is answered first. The Get started
        # box asks none: it gives way to the file.
        if QApplication.activeModalWidget() not in (
                None, window.__dict__.get('_startDialog')):
            return Refused('busy', tr(
                'A box is open in FoamMesh. Answer or close it, then try '
                'again.'))
        return None

    def _openIt(self, request) -> None:
        window = self._window()
        if window is None or self._stop.is_set():
            return
        take = (window.receiveFoamMeshFile if request.action == OPEN
                else window.receiveFoamCad)
        self._opening = take(request.file)

    # -- the folder (its own thread) ------------------------------------- #
    def _watch(self) -> None:
        try:
            tab_state.make_folder(self._folder)
        except OSError as error:
            logger.warning('files sent by Erevnaa.AI are not taken: %s', error)
            return
        # It ends when the tab, and so its folder, is gone.
        while not self._stop.is_set() and self._folder.is_dir():
            try:
                for path in sorted(self._folder.glob('*' + _REQUEST)):
                    if self._stop.is_set():
                        return
                    self._answer(path)
            except OSError:                     # looked at again
                logger.debug('the open folder of the tab', exc_info=True)
            except RuntimeError:
                return                          # the window was deleted
            self._stop.wait(LOOK_EVERY_S)

    def _answer(self, path: Path) -> None:
        request_id = path.name[:-len(_REQUEST)]
        if request_id in self._done or not _ID.match(request_id):
            return
        request = refused = None
        try:
            with open(path, 'rb') as stream:
                data = stream.read(MAX_REQUEST_BYTES)
        except OSError:
            return                              # withdrawn, or not whole yet
        try:
            request = read_request(data, request_id)
            refused = self._ask(request)
        except Refused as error:
            refused = error
        except Exception as error:              # noqa: BLE001 - told the host
            if isinstance(error, RuntimeError):
                raise
            logger.warning('a file sent by Erevnaa.AI was not taken',
                           exc_info=True)
            refused = Refused('failed', tr(
                'FoamMesh could not take the file: {0}').format(error))
        if not path.exists():
            return                              # withdrawn meanwhile
        answer = {'version': VERSION, 'id': request_id, 'ok': refused is None}
        if refused is not None:
            answer['code'] = refused.code
        answer['message'] = '' if refused is None else refused.message
        tab_state.write_whole(self._folder / (request_id + _ANSWER),
                              self._folder / (request_id + '.tmp'), answer)
        self._done.add(request_id)
        tab_state.take_away(path)               # held: not taken twice
        if refused is None:
            self._taken.emit(request)

    def _ask(self, request: Request) -> Refused | None:
        """What the window says; it is asked on its own thread."""
        answer: Future = Future()
        self._asked.emit(request, answer)
        try:
            return answer.result(WINDOW_ANSWERS_WITHIN_S)
        except NoAnswer:
            if answer.cancel():                 # it will not open it later
                return Refused('failed', tr(
                    'FoamMesh did not respond in time. Try again.'))
            return answer.result()


def start(window) -> HostOpenRequests | None:
    """Take the files Erevnaa.AI sends to the tab of *window*, until the
    window is gone. None when the window is in no such tab."""
    folder = os.environ.get(TAB_DIR, '').strip()
    if not folder or not Path(folder).is_absolute():
        return None
    requests = HostOpenRequests(window, folder, parent=window)
    stop = requests._stop
    window.destroyed.connect(lambda *_: stop.set())
    application = QCoreApplication.instance()
    if application is not None:
        application.aboutToQuit.connect(requests.stop)
    requests.start()
    return requests


__all__ = ['HostOpenRequests', 'Refused', 'Request', 'read_request', 'start']
