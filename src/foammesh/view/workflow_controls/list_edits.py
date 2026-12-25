"""An edit of a stored list, put on the list the case holds when it is saved.

DP-7776. A panel that edits one list (layer stacks, point sizes, entity
controls, ...) holds a copy of it, and stored that copy whole: a row added,
changed or removed meanwhile by a connected program or by another page was
lost without a word. The panel keeps what it read beside what it shows, so
what the person changed is known row by row and setting by setting, and only
that is put on the rows stored now. The same setting changed in both places
is said before anything is stored; the next press stores the person's.
"""
from __future__ import annotations

from copy import deepcopy

from foammesh.core import display_unit
from foammesh.core.gmsh.picked_bodies import KEY as PICKED_ON
from foammesh.core.naming import humanise_option

_ABSENT = object()

#: What a row is: a row that became another kind has none of its settings.
_KIND = ('kind', 'type')

#: The settings the mark of the bodies speaks for (DP-7581).
_PICKED = ('tags', 'corners', 'params.')

CHANGED, REMOVED, DROPPED, ADDED = 'changed', 'removed', 'dropped', 'added'


def typed_in(edit) -> bool:
    """DP-7871. Whether the person typed in the line *edit* since this was
    last asked, also when the text came out the same. Leaving a box that
    nobody typed in is no answer to "Pick the entities of that row again"."""
    typed = edit.isModified()
    edit.setModified(False)
    return typed


def typed_entries(text) -> list:
    """DP-8562. The entries of a box of entity tags one of which is no tag:
    whole numbers as numbers, the others as they were typed."""
    parts = str(text).replace(',', ' ').replace(';', ' ').split()
    return [int(part) if part.isdecimal() else part for part in parts]


def _flat(row: dict) -> dict:
    """*row* with each native parameter as a setting of its own."""
    out = {}
    for key, value in row.items():
        if key == 'params' and isinstance(value, dict):
            out.update((f'params.{name}', one) for name, one in value.items())
        else:
            out[key] = value
    return out


def _nested(flat: dict, like: dict) -> dict:
    out = {'params': {}} if 'params' in like else {}
    for key, value in flat.items():
        if key.startswith('params.'):
            out.setdefault('params', {})[key[len('params.'):]] = value
        else:
            out[key] = value
    return out


def _changes(before: dict, after: dict) -> dict:
    before, after = _flat(before), _flat(after)
    return {key: after.get(key, _ABSENT) for key in {*before, *after}
            if before.get(key, _ABSENT) != after.get(key, _ABSENT)}


def _put(mine: dict, shown: dict, base: dict, stored: dict):
    """``(row, settings changed in both places)``."""
    own, theirs = _changes(shown, mine), _changes(base, stored)
    if not own:
        return dict(stored), ()
    if theirs and any(key in own or key in theirs for key in _KIND):
        return dict(mine), tuple(sorted({*own, *theirs} - {PICKED_ON}))
    row = _flat(stored)
    both = tuple(sorted(
        key for key, value in own.items() if key in theirs
        and key != PICKED_ON and theirs[key] != value))
    if any(key.startswith(_PICKED) for key in own):
        own.setdefault(PICKED_ON, _flat(mine).get(PICKED_ON, _ABSENT))
    for key, value in own.items():
        if value is _ABSENT:
            row.pop(key, None)
        else:
            row[key] = value
    return _nested(row, mine), both


def merge_rows(mine, origins, shown, base, stored, name) -> tuple:
    """``(rows, clashes)``: the edit *mine* put on the rows *stored* now.

    *base* is the list as it was read, *shown* the same rows as the panel
    first held them, ``origins[i]`` the row of *shown* that ``mine[i]`` was
    (``None``: added here) and ``name(row)`` what names a row. A clash is
    ``(what, the row here, the row there, settings)``; *rows* then holds the
    person's.
    """
    mine = [dict(row) for row in mine]
    if stored == base:
        return mine, []
    left = list(range(len(stored)))
    place = {}
    for index, row in enumerate(base):
        place[index] = next((one for one in left
                             if name(stored[one]) == name(row)), None)
        if place[index] is not None:
            left.remove(place[index])
    arrived = {name(stored[one]): one for one in left if name(stored[one])}
    result = {one: dict(row) for one, row in enumerate(stored)}
    after, clashes, kept = [], [], set()
    for row, origin in zip(mine, origins):
        at = None
        if origin is not None:
            kept.add(origin)
            at = place[origin]
            if at is None:
                if not _changes(shown[origin], row):
                    continue                    # removed there, untouched here
                clashes.append((REMOVED, row, None, ()))
            else:
                row, both = _put(row, shown[origin], base[origin], stored[at])
                if both:
                    clashes.append((CHANGED, row, stored[at], both))
        if origin is None or name(row) != name(shown[origin]):
            twin = arrived.pop(name(row), None)
            if twin is not None:
                if set(_changes(stored[twin], row)) - {PICKED_ON}:
                    clashes.append((ADDED, row, stored[twin], ()))
                else:
                    row = dict(stored[twin])
                if at is None:
                    at = twin
                else:
                    result[twin] = None
        if at is None:
            after.append(row)
        else:
            result[at] = row
    for index, at in place.items():
        if at is None or index in kept:
            continue
        if _changes(base[index], stored[at]):
            clashes.append((DROPPED, base[index], stored[at], ()))
        result[at] = None                       # removed here
    return [row for _one, row in sorted(result.items())
            if row is not None] + after, clashes


class StoredListEdit:
    """For a panel that edits one stored list (a mixin beside ``QWidget``).

    The panel calls ``_editsStart(stored)`` when it has read the list and
    dropped its own edit, sends ``_editedRows()`` and answers the page's
    ``rowEditClash()``.
    """

    #: The settings that hold a length in model units.
    LENGTH_SETTINGS: tuple = ()
    #: False where a row stands for one patch, point or measure, so two of
    #: them cannot both be kept under other names.
    ROWS_HAVE_NAMES = True

    _edit_base: tuple = ()
    _edit_shown: tuple = ()
    _edit_live: tuple = ()
    #: The stored rows the person has been told of.
    _edit_told = None
    #: The rows, and the row objects, of the edit on its way to the case.
    _edit_sent = None

    def _editsStart(self, stored) -> None:
        self._edit_base = deepcopy(list(stored))
        self._edit_shown = deepcopy(self._editRows())
        # The rows themselves: a row renamed here is still that row.
        self._edit_live = tuple(self._editRows())
        self._edit_told = None
        self._edit_sent = None

    def _editsSent(self) -> None:
        """DP-7981. The edit goes to the case as the rows are now."""
        rows = self._editRows()
        self._edit_sent = deepcopy(rows), tuple(rows)

    def _ownStored(self, sent: dict) -> None:
        """DP-7981. The patch *sent* is stored now, from here: the rows as
        they went are what the next edit starts from. Measured before: a row
        changed again while its own save was on its way was refused as
        "changed elsewhere" by the next save."""
        going, self._edit_sent = self._edit_sent, None
        stored = self._storedNow(sent)
        if going is None or stored is None:
            return                          # nothing of this list was sent
        rows, live = going
        left, base = list(stored), []
        for row in rows:
            same = next((one for one in left
                         if self.rowKey(one) == self.rowKey(row)), None)
            if same is not None:
                left.remove(same)
            # A row removed elsewhere is not in the list that was stored.
            base.append(deepcopy(row if same is None else same))
        self._edit_base, self._edit_shown = base, rows
        self._edit_live, self._edit_told = live, None

    def _editRows(self) -> list:
        """The rows the panel holds, the objects it edits in place."""
        return self._rows

    def _editOrigins(self, rows) -> list:
        """Which row of the list as it was shown each of *rows* is."""
        live = {id(row): index for index, row in enumerate(self._edit_live)}
        origins = [live.get(id(row)) for row in rows]
        free = [index for index in range(len(self._edit_shown))
                if index not in origins]
        for at, row in enumerate(rows):
            if origins[at] is None:         # a panel that copied its rows
                origins[at] = next(
                    (index for index in free
                     if self.rowKey(self._edit_shown[index])
                     == self.rowKey(row)), None)
                if origins[at] is not None:
                    free.remove(origins[at])
        return origins

    def rowName(self, row) -> str:
        """What names *row* to the person."""
        return str(row.get('name') or '').strip()

    def rowKey(self, row) -> str:
        """What makes a row here and one there the same row."""
        return self.rowName(row)

    def _storedNow(self, sent=None):
        """The rows the case stores now (or those of the patch *sent*), or
        ``None`` when they cannot be read: the edit is then stored as it is
        shown."""
        raise NotImplementedError

    def _editMerged(self) -> tuple:
        rows = self._editRows()
        stored = self._storedNow()
        if stored is None:
            return [dict(row) for row in rows], [], None
        merged, clashes = merge_rows(
            rows, self._editOrigins(rows), self._edit_shown, self._edit_base,
            stored, self.rowKey)
        return merged, clashes, stored

    def _editedRows(self) -> list:
        return self._editMerged()[0]

    def rowEditClash(self) -> str:
        """What this edit would undo of the rows stored meanwhile, or ``''``.

        Said once for one state of the case: the next press stores the edit.
        """
        if not self.is_dirty:
            return ''
        _rows, clashes, stored = self._editMerged()
        if not clashes or stored == self._edit_told:
            return ''
        self._edit_told = deepcopy(stored)
        return told(self, self._editTitle(),
                    [self._clashWords(*clash) for clash in clashes])

    def _editTitle(self) -> str:
        return self._table.accessibleName()

    def settingWords(self, key: str, value) -> str:
        """*value* as the panel shows it, ``''`` when it has no short form."""
        if isinstance(value, bool):
            return self.tr('on') if value else self.tr('off')
        if value is _ABSENT or value is None:
            return self.tr('no value')
        if key in self.LENGTH_SETTINGS:
            try:
                return display_unit.typed_length(float(value))
            except (TypeError, ValueError):
                return ''
        if key.startswith('params.') and not isinstance(value, (int, str)):
            return ''                   # may be a length; its unit is unknown
        if isinstance(value, (list, tuple)):
            return ', '.join(str(one) for one in value)
        return f'{value:g}' if isinstance(value, float) else str(value)

    def _clashWords(self, what, row, there, keys) -> str:
        name = self.rowName(row) or self.tr('A row')
        if what == REMOVED:
            return self.tr('%1 was removed elsewhere and changed here.'
                           ).replace('%1', name)
        if what == DROPPED:
            return self.tr('%1 was changed elsewhere and removed here.'
                           ).replace('%1', name)
        if what == ADDED:
            text = (self.tr('%1 was also added elsewhere, with other '
                            'settings; rename it here to keep both.')
                    if self.ROWS_HAVE_NAMES else self.tr(
                        '%1 was also added elsewhere, with other settings.'))
            return text.replace('%1', name)
        parts = []
        mine, there = _flat(row), _flat(there)
        for key in keys:
            words = [self.settingWords(key, one.get(key, _ABSENT))
                     for one in (there, mine)]
            label = (key[len('params.'):] if key.startswith('params.')
                     else humanise_option(key))
            parts.append(label + (self.tr(' (%1 there, %2 here)').replace(
                '%1', words[0]).replace('%2', words[1]) if all(words) else ''))
        return self.tr('%1 was changed elsewhere and here: %2.').replace(
            '%1', name).replace('%2', ', '.join(parts))


def told(panel, title: str, sentences, *, revert: bool = True) -> str:
    """The clashes of one list, and what a second press does. *revert*: the
    page has a Revert and edit."""
    text = ' '.join(sentences)
    return (f'{title}: ' if title else '') + text + ' ' + (panel.tr(
        'Nothing is stored yet. Press again to store what is shown here, or '
        'use Revert and edit to take what the project holds.') if revert
        else panel.tr('Nothing is stored yet. Press again to store what is '
                      'shown here.'))
