#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""New names for several boundaries at once: a prefix with a number, find and
replace, or the side of the body each one lies on.

Only the names are made here. Whether they may be used, and what follows a
name, is the business of the operation that gives them.
"""
from __future__ import annotations

from typing import Mapping

from .ops import RESERVED_NAMES

#: The ways of naming, as the operation takes them.
PREFIX, REPLACE, POSITION = WAYS = ('prefix', 'replace', 'position')

#: What each side of the bounding box is called: low and high of x, y and z.
SIDE_NAMES = (('x_min', 'x_max'), ('y_min', 'y_max'), ('bottom', 'top'))

#: How far from flat, and from the end of the body, a side may be: a part of
#: the body's diagonal.
FLAT = 1e-4


def refused(before: Mapping, after: Mapping, others=()) -> str:
    """Why the names *after* cannot be given to the rows named *before*, or
    ``''``; *others* are the names of the rows that keep theirs."""
    others, seen = set(others), set()
    for key, name in after.items():
        if name in seen:
            return f'Two of them would be called {name!r}.'
        seen.add(name)
        if name == before[key]:
            continue                # not judged: it may be an old import's
        if not name:
            return f'{before[key]!r} would have no name.'
        if name in RESERVED_NAMES:
            return f'OpenFOAM keeps {name!r} for itself.'
        if name in others:
            return f'Another geometry is already called {name!r}.'
    return ''


def with_prefix(names: Mapping, prefix: str, start: int = 1) -> dict:
    """``skin_`` gives ``skin_1``, ``skin_2``… in the order of *names*."""
    return {key: f'{prefix}{number}'
            for number, key in enumerate(names, int(start))}


def replaced(names: Mapping, find: str, new: str) -> dict:
    """*names* with *find* replaced; one without it keeps its name."""
    return {key: name.replace(find, new) if find else name
            for key, name in names.items()}


def side_of(box, body) -> str:
    """The side of *body* the flat surface with the bounds *box* lies on, or
    ``''``. Both are ``(x min, x max, y min, y max, z min, z max)``."""
    reach = FLAT * sum((body[at + 1] - body[at]) ** 2
                       for at in (0, 2, 4)) ** .5
    if not reach > 0:
        return ''
    for axis, (low, high) in enumerate(SIDE_NAMES):
        first, last = box[2 * axis], box[2 * axis + 1]
        if last - first > reach:
            continue
        if abs(first - body[2 * axis]) <= reach:
            return low
        if abs(last - body[2 * axis + 1]) <= reach:
            return high
    return ''


def by_side(names: Mapping, sides: Mapping, taken=()) -> dict:
    """The name of its side for each, numbered where a side has several or
    *taken*, the names of the other surfaces, holds it. One that lies on no
    side keeps its name."""
    held = {}
    for key in names:
        if sides.get(key):
            held.setdefault(sides[key], []).append(key)
    taken = set(taken) | {name for key, name in names.items()
                          if not sides.get(key)}
    out = dict(names)
    for side, keys in held.items():
        if len(keys) == 1 and side not in taken:
            out[keys[0]] = side
            continue
        number = 0
        for key in keys:
            number += 1
            while f'{side}_{number}' in taken:
                number += 1
            out[key] = f'{side}_{number}'
    return out
