"""DP-9139. The small file beside a project file that says who has it open.

The lock of :mod:`project_file` lives in one Windows user's own folders, so a
second user, or a second PC on a shared folder, opened the same project
without a word and each saved over the other. ``<name>.foammesh.lock`` is
written beside the project while it is open and removed when it is closed. It
holds the Windows user, the PC, since when, and the process, which is what
frees a note a crash left behind.

It never stops an open by failing: a folder that cannot be written to, or a
share that does not answer in :data:`WAIT_SECONDS`, is opened as before.
"""
from __future__ import annotations

from datetime import datetime, timezone
import getpass
import json
import os
from pathlib import Path
import platform
import threading

SUFFIX = '.lock'
#: How long a folder is waited for.
WAIT_SECONDS = 3.0


def note_path(project) -> Path:
    project = Path(project)
    return project.with_name(project.name + SUFFIX)


def _me() -> dict:
    try:
        user = getpass.getuser()
    except (OSError, KeyError, ImportError):
        user = ''
    return {'user': user, 'computer': platform.node()}


def _within(work, otherwise=None):
    """*work()*, or *otherwise* when it fails or takes too long."""
    answer = [otherwise]

    def run():
        try:
            answer[0] = work()
        except (OSError, ValueError):
            pass
    thread = threading.Thread(target=run, daemon=True,
                              name='foammesh-open-note')
    thread.start()
    thread.join(WAIT_SECONDS)
    return answer[0]


def _read(project) -> dict | None:
    note = json.loads(note_path(project).read_text(encoding='utf-8'))
    return note if isinstance(note, dict) and note.get('computer') else None


def _running(note: dict) -> bool:
    """Whether the process of a note made on this PC still runs."""
    import psutil
    try:
        started = psutil.Process(int(note['process'])).create_time()
        since = datetime.fromisoformat(note['since']).timestamp()
    except psutil.NoSuchProcess:
        return False
    except (psutil.Error, OSError, KeyError, TypeError, ValueError):
        return True
    # A process number is given out again: one that began after the note
    # was made is another program.
    return started <= since + 2


def holder(project) -> dict | None:
    """Who else has *project* open: ``{user, computer, since,
    same_computer}``; None when nobody does."""
    def look():
        note = _read(project)
        if note is None:
            return None
        here = str(note['computer']).lower() == platform.node().lower()
        if here and (note.get('process') == os.getpid()
                     or not _running(note)):
            return None
        return {'user': str(note.get('user') or ''),
                'computer': str(note['computer']),
                'since': str(note.get('since') or ''),
                'same_computer': here}
    return _within(look)


def claim(project) -> None:
    """Say that this process has *project* open."""
    text = json.dumps({
        **_me(), 'since': datetime.now(timezone.utc).isoformat(),
        'process': os.getpid()})
    _within(lambda: note_path(project).write_text(text, encoding='utf-8'))


def release(project) -> None:
    """Remove the note of this process; one somebody else wrote stays."""
    def take_away():
        note = _read(project)
        if (note is not None and note.get('process') == os.getpid()
                and note['computer'].lower() == platform.node().lower()):
            note_path(project).unlink()
    _within(take_away)
