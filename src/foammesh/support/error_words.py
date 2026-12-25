"""An error as a person reads it, without the name of a class (DP-8112).

"LayerPlanRefusal: element order 2 on ..." tells a person nothing its sentence
does not. The class stays before the errors that are a fault of the program:
of ``KeyError: 'x'`` the text alone says less.
"""
from __future__ import annotations

import re

FAULTS = (LookupError, TypeError, AttributeError, NameError, AssertionError,
          ArithmeticError, ImportError, MemoryError, RecursionError,
          NotImplementedError, SyntaxError)

_CLASS = re.compile(
    r'([A-Za-z_]\w*(?:Error|Exception|Failure|Refusal|Refused|Collision|Fold'
    r'|Landing|Crossing|Mesh)|Exception'
    # DP-8556. Those of the Gmsh runtime that end in none of these.
    r'|SharedQuads|ScriptChanges\w+|RetryCapReached|CannotCut|Unreadable'
    r'|ImportError_|Ends|_Unfit|LayerTip|_Unknown|Crossed): (?=\S)')


def _subclasses(cls):
    yield cls.__name__
    for one in cls.__subclasses__():
        if one.__module__ == 'builtins':
            yield from _subclasses(one)


_FAULT_NAMES = frozenset(
    name for cls in FAULTS for name in _subclasses(cls))


def error_words(error: BaseException) -> str:
    text = str(error).strip()
    if text and not isinstance(error, FAULTS):
        return text
    name = type(error).__name__
    return f'{name}: {text}' if text else name


def without_class(text) -> str:
    """The same for the text of an error of another process."""
    text = str(text or '').strip()
    found = _CLASS.match(text)
    if found and found.group(1) not in _FAULT_NAMES:
        return text[found.end():]
    return text
