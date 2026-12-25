#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""The name of a patch, a zone or a region, as OpenFOAM reads one.

DP-8868, DP-8869. An OpenFOAM word may hold any sign but white space, quotes,
``/``, ``;`` and braces; parentheses only in pairs, so ``wall(hot)`` is one
name and the ``)`` that ends a list is not part of the name before it. It may
begin with a digit. Every reader of a mesh file takes its names from here.
"""
from __future__ import annotations

import re

# Not ``\s``: a name read as latin-1 may hold the byte of a no-break space.
_SIGN = r'[^ \t\r\n\v\f{}();"\'/]'

#: The pattern of one word, without a group of its own.
WORD = (rf'(?<!{_SIGN})(?:{_SIGN}|\((?:{_SIGN}|\({_SIGN}*\))*\))++')
WORD_BYTES = WORD.encode('ascii')

#: ``name {``, where a dictionary with a name begins.
_OPENS = re.compile(rf'({WORD})\s*\{{')


def named_dictionaries(text: str, start: int = 0):
    """``(name, where the name begins, body begins, body ends)`` of each
    ``name { ... }`` of *text* from *start* on, braces inside included."""
    while True:
        found = _OPENS.search(text, start)
        if found is None:
            return
        depth, at = 1, found.end()
        while depth and at < len(text):
            depth += {'{': 1, '}': -1}.get(text[at], 0)
            at += 1
        if depth:
            return
        yield found.group(1), found.start(), found.end(), at - 1
        start = at
