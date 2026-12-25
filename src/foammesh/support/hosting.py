"""Is FoamMesh running inside another program's tab, and how it asks that
program to open a file (DP-7391, DP-7394, user, 2026-12-23).

Erevnaa.AI starts FoamMesh in one of its tabs with ``EREVNAA_HOSTED`` set. It
has its own FoamFlow and SU2Flow, so *Open in FoamFlow* / *Open in SU2Flow*
asks it to open the file, and no person is asked where a program is. The two
talk through a folder the host makes and names in ``EREVNAA_OPEN_REQUESTS``:

* FoamMesh writes ``<id>.request.json``: ``{"version": 1, "id": "<uuid>",
  "app": "foamflow" | "su2flow", "file": "<full path of the .foammesh>",
  "from": "foammesh", "pid": 1234, "created": "2026-12-23T10:15:00Z"}``.
* The host writes ``<id>.answer.json``: ``{"version": 1, "id": "<uuid>",
  "ok": true}`` when it has taken it over (the file need not be open yet), or
  ``"ok": false`` with a ``code`` (:data:`CODES`) and a ``message``, one plain
  sentence.

Both write under another name first and then rename, so neither reads half a
file. FoamMesh waits :func:`answer_seconds` and removes both files. A request
that is no longer there has been withdrawn: the host must not open it.
Whatever the answer, FoamMesh starts nothing itself.

``FOAMMESH_OPEN_REQUESTS`` is the same folder of an earlier host; it is used
when the host sets no ``EREVNAA_OPEN_REQUESTS``.

Read without Qt.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import time
import uuid

from foammesh.support.utils import replace_retrying

HOSTED_ENV = 'EREVNAA_HOSTED'
HOST_RECT_ENV = 'EREVNAA_HOST_RECT'
OPEN_REQUESTS_ENV = 'EREVNAA_OPEN_REQUESTS'
EARLIER_OPEN_REQUESTS_ENV = 'FOAMMESH_OPEN_REQUESTS'
TAB_ID_ENV = 'EREVNAA_TAB_ID'
TAB_DIR_ENV = 'EREVNAA_TAB_DIR'

#: What the host set for the FoamMesh in its tab. A program FoamMesh starts
#: itself has a window of its own and is given none of them.
TAB_VARIABLES = (HOSTED_ENV, HOST_RECT_ENV, OPEN_REQUESTS_ENV,
                 EARLIER_OPEN_REQUESTS_ENV, TAB_ID_ENV, TAB_DIR_ENV)

VERSION = 1
ANSWER_SECONDS = 10.0
EARLIER_ANSWER_SECONDS = 20.0
_LOOK_EVERY = 0.1

NOT_INSTALLED = 'app_not_installed'
NOT_AVAILABLE = 'app_not_available'
FILE_REFUSED = 'file_refused'
FAILED = 'failed'
CODES = (NOT_INSTALLED, NOT_AVAILABLE, FILE_REFUSED, FAILED)


def hosted_in_tab(environ=None) -> bool:
    """True while FoamMesh is hosted by Erevnaa.AI in a tab."""
    environ = os.environ if environ is None else environ
    try:
        return bool(str(environ.get(HOSTED_ENV) or '').strip())
    except Exception:                                       # noqa: BLE001
        return False


def in_a_tab_of_its_own(environ=None) -> bool:
    """DP-7395. True when the host told this window from its others
    (``EREVNAA_TAB_ID``): it has chosen the window for every file."""
    environ = os.environ if environ is None else environ
    return bool(str(environ.get(TAB_ID_ENV) or '').strip())


def request_folder(environ=None) -> Path | None:
    """The folder the host takes requests in, or None (not hosted, or a host
    that does not take any)."""
    environ = os.environ if environ is None else environ
    if not hosted_in_tab(environ):
        return None
    for name in (OPEN_REQUESTS_ENV, EARLIER_OPEN_REQUESTS_ENV):
        text = str(environ.get(name) or '').strip()
        if text:
            return Path(text)
    return None


def answer_seconds(environ=None) -> float:
    """How long the host that names the folder may take to answer."""
    environ = os.environ if environ is None else environ
    return (ANSWER_SECONDS if str(environ.get(OPEN_REQUESTS_ENV) or '').strip()
            else EARLIER_ANSWER_SECONDS)


@dataclass(frozen=True)
class Answer:
    """What the host said. ``code`` is '' when it took the file over."""
    ok: bool
    code: str = ''
    message: str = ''


def ask_to_open(folder, app_id: str, file, *, seconds: float | None = None,
                stopped=None) -> Answer | None:
    """Ask the host to open *file* in *app_id* and wait for its answer.

    ``None`` when it did not answer in time; the request has been withdrawn
    by then. Raises ``OSError`` when the request cannot be written. Blocks, so
    it is called off the window's thread; *stopped* (an ``Event``) ends the
    wait early."""
    folder = Path(folder)
    request_id = str(uuid.uuid4())
    request = folder / f'{request_id}.request.json'
    answer = folder / f'{request_id}.answer.json'
    draft = folder / f'{request_id}.tmp'
    try:
        draft.write_text(json.dumps(
            {'version': VERSION, 'id': request_id, 'app': str(app_id),
             'file': str(Path(file).resolve()), 'from': 'foammesh',
             'pid': os.getpid(),
             'created': datetime.now(timezone.utc).strftime(
                 '%Y-%m-%dT%H:%M:%SZ')}, ensure_ascii=False),
            encoding='utf-8')
        replace_retrying(draft, request)
    except OSError:
        _remove(draft)
        raise
    deadline = time.monotonic() + (answer_seconds() if seconds is None
                                   else seconds)
    found = None
    while found is None and time.monotonic() < deadline \
            and not (stopped is not None and stopped.is_set()):
        time.sleep(_LOOK_EVERY)
        found = _read_answer(answer, request_id)
    _remove(request)
    # An answer written while the request was being taken back still counts.
    # DP-8211. The host may still be writing it, or have it open.
    for _attempt in range(10):
        found = found or _read_answer(answer, request_id)
        if found is not None or not answer.exists():
            break
        time.sleep(0.05)
    _remove(answer)
    return found


def _read_answer(path: Path, request_id: str) -> Answer | None:
    try:
        said = json.loads(path.read_text(encoding='utf-8-sig'))
    except (OSError, ValueError):
        return None                      # not there yet, or not whole yet
    if not isinstance(said, dict) or said.get('id', request_id) != request_id:
        return None
    if said.get('ok') is True:
        return Answer(True)
    code = str(said.get('code') or '')
    return Answer(False, code if code in CODES else FAILED,
                  str(said.get('message') or '').strip())


def _remove(path: Path) -> None:
    """The other side may be reading it just now."""
    for _attempt in range(20):
        try:
            path.unlink(missing_ok=True)
            return
        except OSError:
            time.sleep(0.05)
