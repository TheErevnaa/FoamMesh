"""DP-7472. Paths on a share, which the window's thread never asks about.

Windows waits about 21 seconds for a share that is gone, for every question
put to it. What the window must know of a path on a share is asked on a worker
thread; what the path says itself is read from its text, here.
"""
from __future__ import annotations

import os
from pathlib import Path

#: What ``GetDriveTypeW`` answers for a drive letter that has no disk (a
#: network drive that is disconnected) and for a network drive.
_NOT_LOCAL = (1, 4)


def on_share(path: str | Path) -> bool:
    """Whether *path* lies on a network share, in a WSL distro or on a
    network drive. Never asks the share."""
    if os.name != 'nt':
        return False
    text = os.path.abspath(os.path.expanduser(str(path)))
    if text.startswith(('\\\\?\\', '\\\\.\\')):
        text = text[4:]
        if text[:4].upper() == 'UNC\\':
            return True
    drive = os.path.splitdrive(text)[0]
    if drive.startswith('\\\\'):
        return True
    import ctypes
    return ctypes.windll.kernel32.GetDriveTypeW(drive + '\\') in _NOT_LOCAL


def full_path(path: str | Path) -> str:
    """*path* in full, its links followed; on a share by its text alone."""
    text = os.path.abspath(os.path.expanduser(str(path)))
    return text if on_share(text) else str(Path(text).resolve())


def same_text(path: str | Path) -> str:
    """*path* as two spellings of it are compared, without the disk."""
    return os.path.normcase(os.path.abspath(os.path.expanduser(str(path))))
