"""DP-8547. One case at a time comes into the window.

A case takes seconds to open, and the window answers meanwhile. A second
request to open began at once and ran into the first: the same case was called
open in another program, and its working folder stayed behind. What brings a
case (an open, a new case, a save that goes on in its new file) is held here
from its start to its end. A request that comes in between, by any door, is
refused in words.

Only what is inside the first one goes through: a new case or a save opens
its case as a part of itself. That is known by a context variable, which the
tasks started in there take along.
"""
from __future__ import annotations

import asyncio
import contextlib
import contextvars
from pathlib import Path

from PySide6.QtCore import QCoreApplication

from foammesh.support import shares

OPENING, MAKING, SAVING, CHANGING = 'opening', 'making', 'saving', 'changing'

#: The code a connected program gets with the refusal.
CODE = 'still_opening'

_inside = contextvars.ContextVar('foammesh_case_coming', default=None)


def _tr(text: str) -> str:
    return QCoreApplication.translate('CaseComing', text)


def _name(path) -> str:
    path = Path(str(path))
    return path.stem if path.suffix.lower() == '.foammesh' else path.name


class StillComing(ValueError):
    """Why a request is not taken: another case is on its way."""

    code = CODE


class Coming:
    """The case that is on its way into a window."""

    def __init__(self, kind: str, path=''):
        self.kind, self.path = kind, str(path or '')
        #: The other files that were asked for meanwhile.
        self.left_out: list[str] = []
        self._waiting: list = []

    def text(self) -> str:
        if self.kind == OPENING:
            return (_tr('{0} is still being opened.').format(_name(self.path))
                    if self.path else _tr('The case is still being opened.'))
        return {MAKING: _tr('A new case is still being made.'),
                SAVING: _tr('This case is still being saved as a new file.'),
                CHANGING: _tr('The mesher is still being changed.'),
                }[self.kind]

    def is_file(self, path) -> bool:
        return bool(self.path) and shares.same_text(
            shares.full_path(path)) == shares.same_text(
                shares.full_path(self.path))

    def refuse(self, path='') -> StillComing:
        """The refusal of a request for *path* ('' for one of no file)."""
        if path and self.is_file(path):
            return StillComing(self.text())
        again = _tr('Try again when that is done.')
        if not path:
            return StillComing(f'{self.text()} {again}')
        if _name(path) not in self.left_out:
            self.left_out.append(_name(path))
        return StillComing(' '.join((
            _tr('{0} was not opened.').format(_name(path)), self.text(),
            again)))

    def left_out_text(self) -> str:
        return ' '.join(
            _tr('{0} was not opened, because another case was on its '
                'way.').format(name) for name in self.left_out)


def under_way(window) -> Coming | None:
    """The case on its way into *window*, None without one."""
    return getattr(window, '__dict__', {}).get('_caseComing')


def refusal(window, path='') -> StillComing | None:
    """Why the running code may not bring a case into *window* now."""
    now = under_way(window)
    if now is None or _inside.get() is now:
        return None
    return now.refuse(path)


@contextlib.contextmanager
def held(window, kind: str, path=''):
    """Bring a case into *window*; :class:`StillComing` while another one is
    on its way."""
    refused = refusal(window, path)
    if refused is not None:
        raise refused
    now = under_way(window)
    if now is not None:                         # a part of it
        yield now
        return
    window._caseComing = mine = Coming(kind, path)
    token = _inside.set(mine)
    try:
        yield mine
    finally:
        _inside.reset(token)
        _end(window, mine)


def _end(window, coming: Coming) -> None:
    if under_way(window) is coming:
        window._caseComing = None
    for waiting in coming._waiting:
        if not waiting.done():
            waiting.set_result(None)
    coming._waiting.clear()


def let_go(window) -> None:
    """What the running code brought did not come, and only the notice that
    says so is left. It waits for the person, who may open another case."""
    now = under_way(window)
    if now is not None and _inside.get() is now:
        _end(window, now)


async def settled(window) -> None:
    """Return once no case is on its way into *window*."""
    while (now := under_way(window)) is not None and _inside.get() is not now:
        waiting = asyncio.get_running_loop().create_future()
        now._waiting.append(waiting)
        await waiting


__all__ = ['CHANGING', 'CODE', 'MAKING', 'OPENING', 'SAVING', 'Coming',
           'StillComing', 'held', 'let_go', 'refusal', 'settled', 'under_way']
