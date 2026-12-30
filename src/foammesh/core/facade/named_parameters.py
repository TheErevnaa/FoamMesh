"""The parameters a program sends, by name (DP-9554, DP-9556).

A program that misspelt a parameter was answered as if it had not sent it, and
one that sent a value of the wrong type was told so in the words of the Python
error. Asked only for what comes from outside this process: the window's own
commands carry values of its own.
"""
from __future__ import annotations

import difflib
import inspect
import re
from collections.abc import Mapping
from dataclasses import replace

from .commands import CommandSource
from .errors import FacadeError, ValidationFailedError

_OUTSIDE = (CommandSource.REST, CommandSource.CLI)


class Read(dict):
    """The parameters handed to a handler, and the names it asked for."""

    def __init__(self, values):
        super().__init__(values)
        self.names: list = []
        #: It took all of them at once: which it uses cannot be told.
        self.whole = False

    def _asked(self, name):
        self.names.append(name)

    def __getitem__(self, name):
        self._asked(name)
        return super().__getitem__(name)

    def get(self, name, default=None):
        self._asked(name)
        return super().get(name, default)

    def pop(self, name, *default):
        self._asked(name)
        return super().pop(name, *default)

    def __contains__(self, name):
        self._asked(name)
        return super().__contains__(name)

    # ``dict(this)`` and ``**this`` come here, because ``__iter__`` is ours.
    def __iter__(self):
        self.whole = True
        return super().__iter__()

    def keys(self):
        self.whole = True
        return super().keys()

    def values(self):
        self.whole = True
        return super().values()

    def items(self):
        self.whole = True
        return super().items()

    def copy(self):
        self.whole = True
        return dict(super().items())

    def __or__(self, other):
        return self.copy() | other

    def __ror__(self, other):
        return other | self.copy()

    def __reduce_ex__(self, _protocol):
        return dict, (self.copy(),)


def _schema(descriptor) -> Mapping:
    return getattr(descriptor, 'parameters_schema', None) or {}


def _hint(name, known) -> str:
    near = difflib.get_close_matches(str(name), [str(k) for k in known], 1, 0.6)
    return f'; did you mean {near[0]}?' if near else ''


def refuse_unknown(descriptor, command) -> None:
    """Refuse a name an operation says it does not take."""
    schema = _schema(descriptor)
    if (command.source not in _OUTSIDE
            or schema.get('additionalProperties') is not False
            or getattr(descriptor, 'scope', '') == 'presentation'):
        return
    known = list(schema.get('properties') or {})
    unknown = [name for name in command.parameters or {} if name not in known]
    if unknown:
        name = unknown[0]
        raise ValidationFailedError(
            f'{command.operation} takes no parameter {name}'
            + (_hint(name, known) or (
                f'; it takes {", ".join(known)}' if known
                else '; it takes none')),
            details={'unknown': unknown, 'known': known})


def watched(command):
    """*command* as its handler gets it: what it reads is noted."""
    if command.source not in _OUTSIDE:
        return command
    return replace(command, parameters=Read(command.parameters or {}))


def said_unused(descriptor, command, result):
    """*result* with a warning for each name nothing read."""
    given = command.parameters
    if not isinstance(given, Read) or not hasattr(result, 'warnings') \
            or given.whole:
        return result
    known = _schema(descriptor).get('properties') or {}
    unused = [name for name in dict.keys(given)
              if name not in known and name not in given.names]
    if not unused:
        return result
    return replace(result, warnings=(*result.warnings, *(
        f'{name} was not used: {command.operation} has no such parameter'
        + _hint(name, {*known, *given.names}) for name in unused)))


#: Python's words for a value of the wrong type, and what was wanted.
_WANTED = tuple((re.compile(pattern), wanted) for pattern, wanted in (
    (r'invalid literal for int|cannot be interpreted as an integer',
     'a whole number'),
    (r'could not convert string to float|must be real number'
     r'|a number is required|float\(\) argument|int\(\) argument',
     'a number'),
    (r'not iterable|has no len|not a sequence', 'a list'),
    (r"has no attribute '(items|get|keys|values)'"
     r'|string indices|indices must be|not a mapping|dictionary update',
     'an object of names and values'),
    (r"has no attribute '(strip|lower|upper|split|startswith|encode)'"
     r'|expected str|must be str|argument should be a str|expected string',
     'text'),
    (r'unsupported operand|not supported between|bad operand', 'a number'),
    (r'not subscriptable|too many values|not enough values'
     r'|unhashable|has no attribute|object is not|missing \d+ required'
     r'|unexpected keyword|must have at least|index out of range',
     'a value of another kind')))
_TYPES = {'integer': 'a whole number', 'number': 'a number', 'string': 'text',
          'boolean': 'true or false', 'array': 'a list',
          'object': 'an object of names and values', 'null': 'null'}


def _type_words(schema) -> str:
    kinds = schema.get('type') if isinstance(schema, Mapping) else None
    kinds = [kinds] if isinstance(kinds, str) else list(kinds or ())
    return ' or '.join(_TYPES[kind] for kind in kinds if kind in _TYPES)


def _is_a(value, schema) -> bool:
    kinds = schema.get('type') if isinstance(schema, Mapping) else None
    kinds = (kinds,) if isinstance(kinds, str) else tuple(kinds or ())
    if not kinds:
        return True
    flag = isinstance(value, bool)
    return any((
        'integer' in kinds and isinstance(value, int) and not flag,
        'number' in kinds and isinstance(value, (int, float)) and not flag,
        'string' in kinds and isinstance(value, str),
        'boolean' in kinds and flag,
        'array' in kinds and isinstance(value, (list, tuple)),
        'object' in kinds and isinstance(value, Mapping),
        'null' in kinds and value is None))


def _culprit(error, given: Read, known) -> str | None:
    """The parameter whose value *error* is about, if it can be told."""
    values = dict(dict.items(given))
    wrong = [name for name, value in values.items()
             if not _is_a(value, known.get(name) or {})]
    if len(wrong) == 1:
        return wrong[0]
    said = str(error)
    quoted = [name for name, value in values.items()
              if isinstance(value, (str, int, float))
              and not isinstance(value, bool) and repr(value) in said]
    if len(quoted) == 1:
        return quoted[0]
    # The value itself, in the innermost call that holds it.
    frames, trace = [], error.__traceback__
    while trace is not None:
        frames.append(trace.tb_frame)
        trace = trace.tb_next
    for frame in reversed(frames):
        held = [name for name, value in values.items()
                if value is not None and not isinstance(value, (bool, int))
                and any(one is value for one in frame.f_locals.values())]
        if len(held) == 1:
            return held[0]
    read = [name for name in given.names if name in values]
    return read[-1] if read else (
        next(iter(values)) if len(values) == 1 else None)


def in_words(descriptor, command, error: Exception) -> Exception:
    """*error*, or a refusal that names the parameter it is about.

    Only for Python's own words about a value: an error with a sentence of
    its own says more, and any other is a defect that keeps its name.
    """
    given = command.parameters
    own = error
    if (isinstance(error, ValidationFailedError)
            and isinstance(error.__cause__, Exception)
            and str(error.__cause__) in str(error)):
        error = error.__cause__         # its words, passed on by the handler
    if (not isinstance(given, Read) or isinstance(error, FacadeError)
            or not isinstance(error, (TypeError, ValueError, AttributeError,
                                      IndexError))):
        return own
    said = str(error)
    wanted = next((words for pattern, words in _WANTED
                   if pattern.search(said)), None)
    if wanted is None:
        return own
    schema = _schema(descriptor)
    known = schema.get('properties') or {}
    missing = [name for name in schema.get('required') or ()
               if dict.get(given, name) is None]
    if missing:
        name, words = missing[0], _type_words(known.get(missing[0]) or {})
        message = f'{name} is needed' + (f': {words}' if words else '')
    else:
        name = _culprit(error, given, known)
        if name is None:
            if isinstance(error, (AttributeError, IndexError)):
                return own
            message = (f'{command.operation} was given a value it cannot '
                       f'use, where it needs {wanted}')
        else:
            message = (f'{name} must be '
                       f'{_type_words(known.get(name) or {}) or wanted}')
    return ValidationFailedError(message, details={
        'operation': command.operation,
        **({'parameter': name} if name else {})})


def handled(handler, descriptor, subject, command):
    """What *handler* answers *command*: the value, or what is awaited."""
    if command.source not in _OUTSIDE:
        return handler(subject, command)
    seen = watched(command)

    def refused(error):
        said = in_words(descriptor, seen, error)
        if said is error:
            raise error
        raise said from error

    async def later(value):
        try:
            value = await value
        except Exception as error:                          # noqa: BLE001
            refused(error)
        return said_unused(descriptor, seen, value)

    try:
        value = handler(subject, seen)
    except Exception as error:                              # noqa: BLE001
        refused(error)
    return (later(value) if inspect.isawaitable(value)
            else said_unused(descriptor, seen, value))
