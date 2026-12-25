"""The name one user's FoamMesh windows listen on for files from later starts.

``FoamMesh.exe --import <file>`` hands a FoamCAD model to the window that is
already running (see :mod:`foammesh.view.single_instance`). The windows listen
on a local server whose name is made here from the user and a random value
kept in the user's settings folder, so it is one name per user and another
user of the machine cannot work it out.
"""
from __future__ import annotations

import getpass
import hashlib
import json
import os
import secrets
from pathlib import Path

from foammesh.support.utils import (
    WINDOW_RETRY_SECONDS, replace_retrying)

#: Part of the server name, so a later change of what is sent gets a new name.
PROTOCOL = 'foammesh-import-v1'
#: The file in the user's settings folder that keeps the random value.
NAME_FILE = 'single-instance.json'


def settings_directory() -> Path:
    """The user's FoamMesh settings folder (``~/.FoamMesh``)."""
    from app_properties import meshAppProperties
    return Path.home() / f'.{meshAppProperties.name}'


def _read_salt(target: Path) -> str:
    try:
        salt = json.loads(target.read_text(encoding='utf-8')).get('salt')
    except (OSError, ValueError, AttributeError):
        return ''
    return salt if isinstance(salt, str) and len(salt) >= 32 else ''


def _user_salt(directory: Path) -> str:
    """The random value kept in *directory*, made the first time it is asked.

    ``''`` when the folder can be neither read nor written; the name is then
    made from the user alone.
    """
    target = Path(directory) / NAME_FILE
    salt = _read_salt(target)
    if salt:
        return salt
    fresh = secrets.token_hex(32)
    text = json.dumps({'salt': fresh})
    try:
        Path(directory).mkdir(parents=True, exist_ok=True)
        descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                             0o600)
    except FileExistsError:
        # Another FoamMesh process made it in the meantime; or it is there
        # and cannot be read, and is written again.
        salt = _read_salt(target)
        if salt:
            return salt
        try:
            scratch = target.with_name(f'{NAME_FILE}.{os.getpid()}.tmp')
            scratch.write_text(text, encoding='utf-8')
            replace_retrying(scratch, target, seconds=WINDOW_RETRY_SECONDS)
        except OSError:
            return ''
        return fresh
    except OSError:
        return ''
    with os.fdopen(descriptor, 'w', encoding='utf-8') as handle:
        handle.write(text)
    return fresh


def server_name(directory=None) -> str:
    """The name this user's FoamMesh windows listen on.

    *directory* is the user's settings folder (the default: ``~/.FoamMesh``).
    """
    directory = Path(directory) if directory is not None else settings_directory()
    try:
        user = getpass.getuser()
    except Exception:                                       # noqa: BLE001
        user = ''
    identity = '\n'.join((PROTOCOL, user, str(Path.home()),
                          _user_salt(directory)))
    digest = hashlib.sha256(identity.encode('utf-8')).hexdigest()
    return f'FoamMesh-{digest[:40]}'
