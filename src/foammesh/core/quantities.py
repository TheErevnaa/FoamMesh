#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""One unit ladder, and one precision, for numbers printed side by side.

DP-165. Three lengths that exist to be compared with each other were each
rendered on their own with ``%.4g``, and ``g`` drops the trailing zeros of
whichever component happens to have them. A base cell of 14.12, 14.109 and
14.0 mm reached the screen as ``14.12 x 14.11 x 14``, and a block of 100,
299.9 and 600 mm as ``100 x 299.9 x 600``: one measurement printed to three
precisions, so the component that is a round number reads as a different
kind of number from the two beside it. Equal-looking quantities have to look
equal, so a group is rendered to one decimal count, taken from whichever
component needs the most of them.

The ladder that picks the unit was written twice as well, once for the
viewport readout and once for the sentence beside the picture, the two
copies agreeing by luck rather than by construction. It is written here
once, and both read off it.
"""

from __future__ import annotations

from . import display_unit

#: Descending, because the first rung a value clears is the one it gets.
LADDER = ((1.0, 1.0, 'm'), (1e-3, 1e3, 'mm'), (0.0, 1e6, chr(181) + 'm'))

#: A ceiling on what alignment may add, for a group whose components sit
#: decades apart and whose smallest would otherwise set the width of all.
_MAX_PLACES = 6


def unit_for(value: float) -> tuple[float, str]:
    """The scale factor and suffix a length is shown in: the project's unit,
    and with no project open the unit this size reads best in."""
    if display_unit.is_settled():
        # DP-7718, DP-8009. A ladder of its own put metres and micrometres
        # beside the millimetres of the project, or the other way round.
        return 1.0 / display_unit.metres_per_unit(), display_unit.current()
    magnitude = abs(float(value))
    for threshold, scale, suffix in LADDER:
        if magnitude >= threshold:
            return scale, suffix
    return 1.0, 'm'


def _places(text: str) -> int:
    """How many digits this rendering put after the point."""
    _, _, tail = text.partition('.')
    return len(tail)


def places_for(size: float, figures: int = 5) -> int:
    """The decimals that split something of *size* to *figures* figures.

    DP-7248. For a position: how finely it is given follows the thing it is a
    position on, not how far that thing lies from the origin. Negative for a
    size of many figures, as ``round`` takes it; 0 for no size at all.
    """
    size = abs(float(size))
    if not 0.0 < size < float('inf'):
        return 0
    return figures - 1 - int(f'{size:e}'.partition('e')[2])


def aligned(values) -> list[str]:
    """Each number to four significant figures, all to one decimal count.

    ``%.4g`` on its own is the whole fault: it is a per-number format, and
    these numbers are not read one at a time. A group that spans decades
    falls back on the widest component, capped, because there the disparity
    is the thing worth seeing.
    """
    numbers = [float(value) for value in values]
    if not numbers:
        return []
    # 20,000 mm is a plain size, not 2e+04.
    rendered = [f'{number:.0f}' if 9999 < abs(number) < 1e7
                else f'{number:.4g}' for number in numbers]
    if any('e' in text or 'E' in text for text in rendered):
        return rendered
    places = min(max(_places(text) for text in rendered), _MAX_PLACES)
    return [f'{number:.{places}f}' for number in numbers]


def place_text(point) -> str:
    """A point of a sentence, in metres: ``(0.15, 0.05, 0.05) m``.

    DP-8148. Written so, the window shows it in the project's unit like every
    other length (``display_unit.in_text``). Without the unit, or with spaces
    between the figures, it stayed in metres beside a point in millimetres.
    """
    return '(' + ', '.join(aligned(
        round(float(value), 9) + 0.0 for value in point)) + ') m'


def _written_out(numbers) -> list[str]:
    """DP-9406. Sizes too small (or large) for ``%.4g`` without an exponent:
    "0.0001 x 9.972e-05" was two ways of writing one size. One decimal count,
    enough for four figures of the largest."""
    largest = max(map(abs, numbers))
    places = max(places_for(largest, 4), 0)
    return [f'{number:.{places}f}' for number in numbers]


def format_group(values, separator: str = ' × ') -> str:
    """The aligned numbers joined, in the unit the largest of them wants."""
    numbers = [float(value) for value in values]
    if not numbers:
        return ''
    scale, suffix = unit_for(max(abs(number) for number in numbers))
    scaled = [number * scale for number in numbers]
    texts = aligned(scaled)
    if any('e' in text for text in texts):
        texts = _written_out(scaled)
    body = separator.join(texts)
    return f'{body} {suffix}'


def agreeing(count, singular: str, plural: str = '') -> str:
    """The form that agrees with a count: "shell"/"shells", "is"/"are".

    DP-199. Seventy-eight screen strings spelled the plural 'cell(s)',
    'body(ies)', 'cavity(ies)' -- in a sentence that had already counted the
    things. A reader who is told there are three of something does not need
    to be asked to pick the ending; the writer knows the number, and
    parenthesising the ending is the writer declining to use it.

    Most of those sentences put the number immediately before the noun, and
    those take :func:`count_text`. This is for the rest: the ones that name
    the things instead of counting them, where the number is the length of a
    list about to be read out and a second count would say the same thing
    twice -- and the verbs and pronouns further along the same sentence,
    which have to agree with that number as well. A default plural of
    ``singular + 's'`` serves the nouns; a verb passes both forms.

    The comparison is against the count as given, not against ``int(count)``,
    because a fractional quantity is not singular: a box half a diagonal
    larger takes 'diagonals', and truncating 0.5 to 0 or 1.5 to 1 would get
    one of those two wrong.
    """
    return singular if count == 1 else (plural or singular + 's')


def count_text(count, singular: str, plural: str = '') -> str:
    """"1 cell", "1,284 cells" -- the one spelling for "how many".

    DP-175. Three private copies of this function lived in three modules --
    ``_plural`` in the mesh presentation rules, ``_summary`` in the
    display-control view modes and ``_count`` beside the cell counter -- and
    two of them were the same six lines with the first two arguments in
    opposite orders. The places that used none of them wrote the number with
    ``str()`` and got ``Highlighted 1284 failed cell(s)`` in the same status
    bar that says ``skewFaces: 1,284 cells.`` about the same set.

    DP-199 moved it here from the presentation rules, which import from this
    module already, so that the core -- where the other sixty-odd counts are
    written -- can reach it without reaching through the mesh package.
    """
    count = int(count)
    return f'{count:,} {agreeing(count, singular, plural)}'


#: DP-8543. How many names a sentence spells out before it counts the rest.
NAMES_SHOWN = 6

#: The names on one line of a tooltip that has them all.
_TIP_ROW = 12


def names_text(names, separator: str = ', ') -> str:
    """The names of a sentence: all of a few, else the first and how many more.

    DP-8543. A part of 906 walls had them all written out as running text, and
    the settings under it stood several page heights down.
    """
    names = [str(name) for name in names]
    if len(names) <= NAMES_SHOWN + 1:       # "and 1 more" is no shorter
        return separator.join(names)
    return (separator.join(names[:NAMES_SHOWN]) + ' and '
            + count_text(len(names) - NAMES_SHOWN, 'more', 'more'))


def names_tip(names) -> str:
    """Every name, in lines a tooltip can show; blank where
    :func:`names_text` leaves none out."""
    names = [str(name) for name in names]
    if len(names) <= NAMES_SHOWN + 1:
        return ''
    return ',\n'.join(', '.join(names[at:at + _TIP_ROW])
                      for at in range(0, len(names), _TIP_ROW))
