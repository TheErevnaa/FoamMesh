"""What an error raised by an operation says to whoever sent it (DP-9552).

The local API turned a wrong value, a path that is not there and a name that
cannot be used into refusals with a code; the command line knew only the
refusals the facade makes and ended in a traceback for the others. Both ask
here.
"""
from __future__ import annotations

import errno
from dataclasses import dataclass, field

from .errors import FacadeError

#: DP-7444. What an ``OSError`` says when the name itself cannot be used.
_BAD_NAME_ERRNO = (errno.EINVAL, errno.ENAMETOOLONG)
_BAD_NAME_WINERROR = (123, 161, 206)


@dataclass(frozen=True)
class Refusal:
    code: str
    message: str
    details: dict = field(default_factory=dict)
    #: False for what is not the caller's doing (a full disk).
    callers: bool = True

    def to_dict(self) -> dict:
        return {'code': self.code, 'message': self.message,
                'details': self.details}


def _path_code(error: OSError) -> str | None:
    if isinstance(error, FileNotFoundError):
        return 'path_not_found'
    if isinstance(error, (PermissionError, NotADirectoryError,
                          IsADirectoryError)):
        return 'path_not_accessible'
    if isinstance(error, FileExistsError):
        return 'already_exists'
    if (error.errno in _BAD_NAME_ERRNO
            or getattr(error, 'winerror', None) in _BAD_NAME_WINERROR):
        return 'path_not_accessible'
    return None


def refusal_of(error: Exception) -> Refusal | None:
    """The refusal *error* is, or None for a defect of the program."""
    if isinstance(error, FacadeError):
        return Refusal(error.code, str(error),
                       dict(getattr(error, 'details', None) or {}))
    kind = type(error).__name__
    if isinstance(error, OSError):
        code, path = _path_code(error), error.filename
        what = error.strerror or str(error) or kind
        return Refusal(code or 'io_error', f'{what}: {path}' if path else what,
                       {'path': None if path is None else str(path),
                        'exception': kind}, callers=code is not None)
    if isinstance(error, (KeyError, TypeError, ValueError)):
        what = (f'missing parameter {error.args[0]!r}'
                if isinstance(error, KeyError) and error.args
                else str(error) or kind)
        return Refusal('validation_failed', what, {'exception': kind})
    return None
