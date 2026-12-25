#!/usr/bin/env python3
"""How a number is written, for the code that runs inside the runtime.

DP-199. The host has these rules in ``foammesh.core.quantities``, and every
count and every place the application writes goes through them. The runner cannot: it is
executed by the Gmsh interpreter inside the WSL runtime, where the only things
on the path are this directory and the standard library, so importing anything
from ``foammesh`` is not available to it at all.

So the rules sit here as well, beside the runner that needs them, the way
``shell_topology`` and ``field_graph`` sit beside it for the same reason. They
are a few lines of arithmetic, they have no dependencies, and the gate
that forbids a bracketed plural reads this tree too, so a copy that drifted
would be caught by the very sentence it was written to fix.
"""

from __future__ import annotations

#: The most decimals a group of numbers is given.
_MAX_PLACES = 6


def aligned(values) -> list:
    """Each number to four significant figures, all to one decimal count."""
    numbers = [float(value) for value in values]
    if not numbers:
        return []
    rendered = [f'{number:.0f}' if 9999 < abs(number) < 1e7
                else f'{number:.4g}' for number in numbers]
    if any('e' in text for text in rendered):
        return rendered
    places = min(max(len(text.partition('.')[2]) for text in rendered),
                 _MAX_PLACES)
    return [f'{number:.{places}f}' for number in numbers]


def place_text(point) -> str:
    """A point of a sentence, in metres: ``(0.15, 0.05, 0.05) m`` (DP-8148)."""
    return '(' + ', '.join(aligned(
        round(float(value), 9) + 0.0 for value in point)) + ') m'


def agreeing(count, singular: str, plural: str = '') -> str:
    """The form that agrees with a count: ``volume``/``volumes``, ``is``/``are``.

    The comparison is against the count as given rather than ``int(count)``,
    because a fractional quantity is not singular: a box half a diagonal
    larger takes ``diagonals``.
    """
    return singular if count == 1 else (plural or singular + 's')


def count_text(count, singular: str, plural: str = '') -> str:
    """The one spelling for how many: ``1 volume``, ``1,284 volumes``."""
    count = int(count)
    return f'{count:,} {agreeing(count, singular, plural)}'


#: DP-8543. How many names a sentence spells out before it counts the rest.
NAMES_SHOWN = 6


def names_text(names) -> str:
    """The names of a sentence: all of a few, else the first and how many more."""
    names = [str(name) for name in names]
    if len(names) <= NAMES_SHOWN + 1:       # "and 1 more" is no shorter
        return ', '.join(names)
    return (', '.join(names[:NAMES_SHOWN]) + ' and '
            + count_text(len(names) - NAMES_SHOWN, 'more', 'more'))
