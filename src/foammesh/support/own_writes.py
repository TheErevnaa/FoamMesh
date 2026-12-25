"""DP-7517. Which of a case's own files this program wrote last.

``Project`` watches the FoamMesh files of an open case for changes made by
another program. FoamMesh writes the same files itself, from many places and
at any moment, so each writer records what it left behind; a file that still
is what was recorded was not changed by anyone else.
"""
from __future__ import annotations

import os
from pathlib import Path

#: path -> (size, modification time) as FoamMesh left it.
_LEFT: dict[str, tuple[int, int]] = {}


def signature(path: str | Path) -> tuple[int, int] | None:
    """The size and the modification time of *path*; None without it."""
    try:
        found = os.stat(path)
    except OSError:
        return None
    return found.st_size, found.st_mtime_ns


def record(path: str | Path) -> None:
    """*path* was just written by FoamMesh."""
    left = signature(path)
    if left is not None:
        _LEFT[_key(path)] = left


def is_own(path: str | Path) -> bool:
    """Whether *path* is as FoamMesh last wrote it."""
    left = _LEFT.get(_key(path))
    return left is not None and left == signature(path)


def _key(path) -> str:
    # DP-9019. By the real folder: inside a program that redirects its local
    # application data, and through a junction, one file has two names, and
    # FoamMesh's own write was called a change made outside.
    return os.path.normcase(os.path.realpath(path))
