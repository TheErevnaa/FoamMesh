"""The theme of the program that started FoamMesh, when one shares it.

A desktop shell that hosts FoamMesh in a tab (Erevnaa_AI) shares its own
light or dark look with the programs it starts, through two environment
variables:

* ``EREVNAA_THEME`` -- ``light`` or ``dark``, the shell's look when FoamMesh
  started;
* ``EREVNAA_THEME_FILE`` -- a JSON file, ``{"theme": "light"}`` or
  ``{"theme": "dark"}``, the shell rewrites whenever its look changes.

With ``EREVNAA_THEME`` set, FoamMesh shows that theme for this run only (it is
never written to the settings) and follows the file. Neither set, nothing
changes. Any other value, a missing file or an unreadable one means "keep
what is on screen"; none of it may stop the start.
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path

from PySide6.QtCore import QFileSystemWatcher, QObject, QTimer

logger = logging.getLogger(__name__)

HOST_THEME_ENV = 'EREVNAA_THEME'
HOST_THEME_FILE_ENV = 'EREVNAA_THEME_FILE'
HOST_THEMES = ('light', 'dark')
#: The shell may write the file in more than one step; the read waits for
#: the burst of change signals to settle.
SETTLE_MS = 80


def _theme(value) -> str | None:
    text = str(value or '').strip().lower()
    return text if text in HOST_THEMES else None


def host_theme(environ=None) -> str | None:
    """``'light'`` or ``'dark'`` from ``EREVNAA_THEME``; ``None`` otherwise."""
    environ = os.environ if environ is None else environ
    try:
        return _theme(environ.get(HOST_THEME_ENV))
    except Exception:                                       # noqa: BLE001
        return None


def host_theme_file(environ=None) -> Path | None:
    """The file named by ``EREVNAA_THEME_FILE``, if one is named."""
    environ = os.environ if environ is None else environ
    try:
        value = str(environ.get(HOST_THEME_FILE_ENV) or '').strip()
    except Exception:                                       # noqa: BLE001
        return None
    return Path(value) if value else None


def read_theme_file(path) -> str | None:
    """The theme the file holds; ``None`` for a missing, empty or bad file."""
    try:
        text = Path(path).read_text(encoding='utf-8-sig')
        data = json.loads(text) if text.strip() else None
    except (OSError, ValueError):
        return None
    return _theme(data.get('theme')) if isinstance(data, dict) else None


class HostThemeWatch(QObject):
    """Watch the shell's theme file and its folder; hand each theme on.

    The file may be replaced rather than edited, and the watcher drops a
    replaced file, so its path is added again after every change.
    """

    def __init__(self, path, on_theme, parent=None):
        super().__init__(parent)
        self._path = Path(path)
        self._on_theme = on_theme
        self._stopped = False
        self._watcher = QFileSystemWatcher(self)
        self._settle = QTimer(self)
        self._settle.setSingleShot(True)
        self._settle.setInterval(SETTLE_MS)
        self._settle.timeout.connect(self._read)
        self._watcher.fileChanged.connect(self._changed)
        self._watcher.directoryChanged.connect(self._changed)
        self._rearm()

    @property
    def path(self) -> Path:
        return self._path

    @property
    def active(self) -> bool:
        return not self._stopped

    def watched(self) -> list[str]:
        return list(self._watcher.files()) + list(self._watcher.directories())

    def _rearm(self) -> None:
        if self._stopped:
            return
        try:
            folder = self._path.parent
            if folder.is_dir() and str(folder) not in self._watcher.directories():
                self._watcher.addPath(str(folder))
            if self._path.is_file() and not self._watcher.files():
                self._watcher.addPath(str(self._path))
        except (OSError, RuntimeError):
            logger.debug('host theme: cannot watch %s', self._path, exc_info=True)

    def _changed(self, _path='') -> None:
        if not self._stopped:
            self._settle.start()

    def _read(self) -> None:
        if self._stopped:
            return
        self._rearm()
        theme = read_theme_file(self._path)
        if theme is None:
            return                      # half written: the next change brings it
        try:
            self._on_theme(theme)
        except Exception:                                   # noqa: BLE001
            logger.warning('host theme: applying %s failed', theme, exc_info=True)

    def check_now(self) -> None:
        """Read the file at once (a change made before the watch began)."""
        self._read()

    def stop(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        self._settle.stop()
        paths = self.watched()
        if paths:
            self._watcher.removePaths(paths)
