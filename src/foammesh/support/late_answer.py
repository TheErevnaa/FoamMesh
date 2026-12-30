"""The answer to a write or a question, given to the page that asked.

DP-8081. A page asks and goes on; the answer comes later. The next case may
have taken the page away by then, and its code runs all the same: "Internal
C++ object already deleted" in the log. Nobody is there to be told, so that
answer is dropped. What the code does before it touches the page (the next
write of a chain) is still done.

DP-9031. The page may still be there and its case closed: it then asks the
case for its new values and is told that none is open. Dropped as well.
"""
from __future__ import annotations

from functools import partial
import logging
import sys

logger = logging.getLogger(__name__)


def give(answer, *args) -> None:
    """Call *answer* with *args*, unless what it speaks to is gone."""
    try:
        answer(*args)
    except RuntimeError as error:
        if not (getattr(error, 'no_case_is_open', False)
                or of_a_gone_page(answer)):
            raise
        logger.debug('an answer came after its page or its case was closed: '
                     '%s', error)


def of_a_gone_page(answer) -> bool:
    """Whether *answer* belongs to a widget that has been deleted: the owner
    of the method, or what the function (and those it calls) was made with."""
    shiboken = sys.modules.get('shiboken6')
    if shiboken is None:                        # no window in this process
        return False
    seen, waiting = set(), [answer]
    while waiting:
        one = waiting.pop()
        if id(one) in seen:
            continue
        seen.add(id(one))
        if isinstance(one, shiboken.Object):
            if not shiboken.isValid(one):
                return True
            continue
        if isinstance(one, partial):
            waiting += [one.func, *one.args]
        owner = getattr(one, '__self__', None)
        if owner is not None:
            waiting.append(owner)
        for cell in getattr(one, '__closure__', None) or ():
            try:
                waiting.append(cell.cell_contents)
            except ValueError:                  # not set yet
                continue
    return False
