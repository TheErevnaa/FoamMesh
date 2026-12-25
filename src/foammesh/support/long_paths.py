"""DP-8163. Files whose path is longer than Windows allows.

Where long paths are switched off, a file with a longer path cannot be made or
opened: "[WinError 3] The system cannot find the path specified".
"""
from __future__ import annotations

import os
import shutil
import uuid
from pathlib import Path

#: The longest path of a file, and of a folder that is made.
FILE_LIMIT = 259
FOLDER_LIMIT = 247


def limited() -> bool:
    """Whether Windows holds this program to :data:`FILE_LIMIT`."""
    if os.name != 'nt':
        return False
    import ctypes
    asked = getattr(ctypes.WinDLL('ntdll'), 'RtlAreLongPathsEnabled', None)
    if asked is None:
        return True
    asked.restype = ctypes.c_ubyte
    return not asked()


def unlimited(path) -> Path:
    """*path* spelt so that no limit holds for it, for a folder the program
    makes for itself and renames when it is done."""
    text = os.path.abspath(str(path))
    if os.name != 'nt' or text.startswith('\\\\?\\'):
        return Path(text)
    if text.startswith('\\\\'):
        return Path('\\\\?\\UNC\\' + text[2:])
    return Path('\\\\?\\' + text)


def beside(target, word: str, *, token: str = '', suffix: str = '',
           deepest: int = 0) -> Path:
    """DP-8172. A name of the program's own beside *target*, for what is not
    ready yet or is put aside; without the name of the target, which would be
    in the path twice. *deepest* is how many letters the files in it have
    below it: where they pass the limit it is spelt without one."""
    token = (token or uuid.uuid4().hex)[:8]
    one = Path(target).with_name(f'.foammesh-{word}-{token}{suffix}')
    if len(str(one)) + deepest > FOLDER_LIMIT and limited():
        return unlimited(one)
    return one


def deepest_in(folder) -> int:
    """How many letters the longest path in *folder* has below it."""
    folder = str(unlimited(folder) if limited() else folder)
    return max((len(os.path.join(root, name)) - len(folder)
                for root, _folders, names in os.walk(folder)
                for name in names), default=0)


def spelt(path) -> str:
    """*path* as a person knows it."""
    text = str(path)
    if text.startswith('\\\\?\\UNC\\'):
        return '\\\\' + text[8:]
    return text[4:] if text.startswith('\\\\?\\') else text


def was_too_long(error: OSError) -> bool:
    """Whether *error* came of a path that is too long."""
    if isinstance(error, shutil.Error):         # a list of what failed
        return limited() and any(
            len(str(target)) > FOLDER_LIMIT and any(
                code in str(why) for code in ('[Errno 2]', '[WinError 3]',
                                              '[WinError 206]'))
            for _source, target, why in error.args[0])
    longest = max(len(str(name)) for name in
                  (error.filename or '', error.filename2 or ''))
    return (isinstance(error, FileNotFoundError) and longest > FOLDER_LIMIT
            and limited())


def no_room(folder) -> str:
    """What a person reads when the files of a case do not fit in *folder*."""
    return (f'the files of the case do not fit in the folder {folder}, '
            f'because Windows allows {FILE_LIMIT} characters in the path of a '
            f'file. Give the case a shorter name, or choose a working folder '
            f'nearer the top of the drive in Settings > Preferences > '
            f'OpenFOAM runtime.')


def ending_refused(path) -> str:
    """The first name in *path* Windows cannot keep, or ``''`` (DP-8882).

    It drops a dot at the end of a name, and a space there makes the folder
    impossible to write into.
    """
    path = Path(path)
    return next((name for name in path.parts[bool(path.anchor):]
                 if name.endswith((' ', '.')) and name not in ('.', '..')),
                '')


def no_room_for_export(folder) -> str:
    """DP-8183. The same of an export written to *folder*."""
    return (f'The files of the export do not fit in {folder}, because Windows '
            f'allows {FILE_LIMIT} characters in the path of a file. Give the '
            f'export a shorter name, or a folder nearer the top of the drive. '
            f'Nothing has been exported.')
