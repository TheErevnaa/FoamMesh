"""Names OpenFOAM reads as words (shared by the writer and the pages)."""
from __future__ import annotations

import hashlib
import re
from collections import Counter
from collections.abc import Mapping

#: What ends or breaks a dictionary word, or cannot be in a file name.
_BREAKS_A_WORD = re.compile(r'''[\s"'/\\;{}()\[\]#$:<>|?*,=]''')

#: What a cell zone name keeps of a volume's: letters, digits, _ and .
_NOT_IN_A_ZONE = re.compile(r'[^\w.]')


def shape_word(name) -> str:
    """The word a drawn shape called *name* is written under.

    DP-7565. A box called `2nd_zone` or `box (1)` was written as it was typed,
    and castellation stopped on a parser error that did not name the shape. A
    name that is a word already is written unchanged.
    """
    name = _BREAKS_A_WORD.sub('_', str(name or ''))
    return name if name[:1].isalpha() or name[:1] == '_' else f'shape_{name}'


def cell_zone_word(name) -> str:
    """The cell zone name a volume called *name* is written as.

    CHT1. OpenFOAM's tokeniser reads a leading digit as a number:
    `cellZone 02_pipe_solid_r10to12mm_L500mm;` died at castellation on
    `wrong token type - expected word, found ... integer 2`, MEASURED live on
    the issue's files, whose volumes are named after them. The name is kept
    and made a word, not refused: a file name is not something a user chose
    as a zone name. CHT2 item 7: the Domain & regions page shows this
    name beside the volume's own, so it is one function for both. DP-7693:
    the same for a space, as in the ``Part 1 solid 1`` a CAD file's bodies
    are called by.
    """
    name = _NOT_IN_A_ZONE.sub('_', str(name or ''))
    return f'zone_{name}' if name and not name[0].isalpha() else name


def cell_zone_words(names) -> dict[str, str]:
    """``{volume name: the cell zone it is written as}`` for *names* together.

    DP-7808. `a-b.stl` and `a b.stl` are two bodies and one word, and the
    dictionaries were refused until one was renamed. A name that is a word
    already keeps it; of the others the first takes the word and the next are
    numbered (``a_b_2``).
    """
    names = list(dict.fromkeys(str(name or '') for name in names))
    words: dict[str, str] = {}
    for name in sorted(names, key=lambda name: cell_zone_word(name) != name):
        word = stem = cell_zone_word(name)
        number = 2
        while word and word in words.values():
            word, number = f'{stem}_{number}', number + 1
        words[name] = word
    return words


def cell_zone_names(document) -> list[str]:
    """The names of the volumes *document* types cell zone, in its order."""
    rows = (document or {}).get('geometry') or {}

    def text(value) -> str:
        return str(getattr(value, 'value', value) or '')

    def order(key):
        key = str(key)
        return (0, int(key), '') if key.isdigit() else (1, 0, key)

    return [text(rows[key].get('name')) for key in sorted(rows, key=order)
            if isinstance(rows[key], Mapping)
            and text(rows[key].get('gType')) == 'volume'
            and text(rows[key].get('cfdType')) == 'cellZone']


#: What OpenFOAM reads as one word and every file system takes as a folder.
_A_WORD = re.compile(r'[A-Za-z_](?:[A-Za-z0-9_.+-]*[A-Za-z0-9_+-])?')


def region_word(name) -> str:
    """The word a region called *name* is written under.

    DP-7743. A region is a cell zone, a folder in ``constant`` and an entry of
    several dictionaries, and its name was written there as it was typed. A
    name with a space (every CAD body's own name, `Part 1 solid 1`), a letter
    with a mark on it or a leading digit stopped the export in
    ``splitMeshRegions``.
    """
    from foammesh.core.geometry.prepared import solver_stem

    text = str(name or '').strip()
    word = solver_stem(text)
    if word.startswith('patch') and not text.lower().startswith('patch'):
        # `solver_stem` names boundaries; a region is no patch.
        word = 'region' + word[len('patch'):]
    return word


def zone_words(labels: dict) -> dict:
    """``{token: word}`` for the regions *labels* (``{token: name}``) names.

    DP-7743. What the Gmsh route publishes each region's cell zone under, and
    what its export looks for. Two names that make one word are told apart by
    the eight characters every clashing name of this route ends in; without
    them the two bodies became one zone.
    """
    words = {token: region_word(name) for token, name in labels.items()
             if str(name or '').strip()}
    held = Counter(word.lower() for word in words.values())
    return {token: word if held[word.lower()] == 1 else told_apart(word, token)
            for token, word in words.items()}


def told_apart(word: str, token) -> str:
    """*word* with the eight characters that stand for *token* behind it."""
    digest = hashlib.sha256(str(token).encode('utf-8')).hexdigest()[:8]
    return f'{word}_{digest}'


def table_words(names) -> list[str]:
    """The word of each region of the ``region`` table, in its order.

    DP-7743. A name that is a word already is kept as it was typed; another is
    made one. Two that would share a folder are numbered (``air_2``), and one
    typed as a word keeps it: folders do not tell ``Air`` from ``air``.
    """
    names = [str(name or '') for name in names]
    words: dict[int, str] = {}
    taken: set[str] = set()
    fits = [bool(_A_WORD.fullmatch(name)) for name in names]
    for plain in (True, False):
        for index, name in enumerate(names):
            if index in words or fits[index] is not plain:
                continue
            word = stem = name if plain else region_word(name)
            number = 2
            while word.lower() in taken:
                word, number = f'{stem}_{number}', number + 1
            taken.add(word.lower())
            words[index] = word
    return [words[index] for index in range(len(names))]
