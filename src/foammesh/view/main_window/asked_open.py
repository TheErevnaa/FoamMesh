"""What became of one case that was opened, made or started from an example.

DP-7877, DP-7878, DP-7879. The window says it in boxes and on the status line,
where only the person sees it. A connected program that presses the same
buttons (``get_started_api``) gets it as the answer: each open notes here,
while it runs, whether the case opened, why not, and what became of unsaved
work a stopped session left.

The note belongs to the task of its open (a context variable), so two opens
under way at once do not write into each other's.
"""
from __future__ import annotations

import asyncio
import contextlib
import contextvars

from PySide6.QtWidgets import QMessageBox

from foammesh.core.facade.left_work import CHOICES, DISCARD, RECOVER

_current = contextvars.ContextVar('foammesh_asked_open', default=None)

_BUTTONS = {RECOVER: QMessageBox.StandardButton.Yes,
            DISCARD: QMessageBox.StandardButton.No}


class AskedOpen:
    def __init__(self, path='', leftover=None, read_only=False,
                 take_over=False):
        self.path = str(path)
        #: DP-9139. The answers to a file somebody else has open.
        self.read_only, self.take_over = bool(read_only), bool(take_over)
        #: Whether a connected program pressed the button.
        self.by_program = False
        #: The answer given for work a stopped session left, None without one.
        self.leftover = leftover
        self.opened = False
        self.refusal, self.code = '', None
        #: ``cases:open``'s ``left_work``; ``cases:create``'s
        #: ``physics_preset``; why the mesh size was not set.
        self.left_work = None
        self.physics_preset = None
        self.settings_refusal = ''
        #: As in the answer of ``cases:open``: the file lacks its last save.
        self.warnings = None
        #: The question about the left work while it waits, as an answer.
        self.waits = None
        self.task = None
        self._box = None

    def answer(self, choice: str) -> None:
        """Press the button of the waiting question."""
        self.leftover, self.waits = choice, None
        self._box.answer(_BUTTONS[choice])


def current() -> AskedOpen | None:
    return _current.get()


@contextlib.contextmanager
def during(asked: AskedOpen | None):
    """What starts in here is noted in *asked*; with None, nowhere."""
    token = _current.set(asked)
    try:
        yield asked
    finally:
        _current.reset(token)


def opening(file):
    """The note of the open of *file* that starts now."""
    asked = current()
    if asked is None or asked.path != str(file) or asked.opened:
        asked = AskedOpen(file)
    if asked.task is None:
        asked.task = asyncio.current_task()
    return during(asked)


def opened() -> None:
    asked = current()
    if asked is not None:
        asked.opened = True


def refused(reason, code=None) -> None:
    asked = current()
    if asked is not None:
        asked.refusal, asked.code = str(reason), code or asked.code


def warned(notice) -> None:
    asked = current()
    if asked is not None:
        asked.warnings = [str(notice)]


def left_work(**note) -> None:
    asked = current()
    if asked is not None:
        asked.left_work = note


@contextlib.contextmanager
def question(window, box, error):
    """Held while *box* asks what to do with the work *error* names."""
    asked = current()
    if asked is None:
        yield
        return
    asked._box = box
    asked.waits = {
        'state': 'waiting', 'project_file': asked.path, 'code': error.code,
        'message': error.message, 'leftover': list(CHOICES),
        'file_is_newer': bool(error.details.get('file_is_newer')),
        'folder_has_no_mesh': bool(error.details.get('folder_has_no_mesh'))}
    window._leftWorkQuestion = asked
    try:
        yield
    finally:
        asked.waits = asked._box = None
        if window.__dict__.get('_leftWorkQuestion') is asked:
            window._leftWorkQuestion = None
