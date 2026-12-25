"""A box typed in here and changed elsewhere before it is stored (DP-7886).

A page keeps what is typed until Update or Proceed, and a value a connected
program or another page stored in that box meanwhile was overwritten without a
word. The page remembers what each box held when it was last read from the
case; a box whose stored value is another one by now is said first, and the
next press stores the person's (as ``list_edits`` does for rows).
"""
from __future__ import annotations

from foammesh.core import display_unit
from foammesh.core.naming import humanise_option

#: The longest value a sentence quotes; a list of rows is only named.
_LONGEST = 40


def _raw(value):
    return getattr(value, 'value', value)


def _alike(left, right) -> bool:
    left, right = _raw(left), _raw(right)
    if left in (None, '') or right in (None, ''):
        return left in (None, '') and right in (None, '')
    if isinstance(left, bool) or isinstance(right, bool):
        return str(left).lower() == str(right).lower()
    try:
        left, right = float(left), float(right)
        return abs(left - right) <= 1e-12 * max(abs(left), abs(right))
    except (TypeError, ValueError):
        return str(left) == str(right)


class TypedOverStored:
    """For a page or panel of boxes (a mixin beside ``QWidget``) that holds
    ``_client``, ``_pending`` and ``_editors``."""

    #: field id -> what the case stored when the box was last read.
    _boxes_read = None
    #: field id -> the stored value the person has been told of.
    _boxes_told = None

    def _boxRead(self, field_id: str, value) -> None:
        """The box of *field_id* was read again: it shows *value*, stored."""
        if self._boxes_read is None:
            self._boxes_read, self._boxes_told = {}, {}
        self._boxes_read[field_id] = _raw(value)
        self._boxes_told.pop(field_id, None)

    def _boxFollowed(self, field_id: str, renamed) -> None:
        """DP-8521. The stored value of the box took the new name of a
        surface: that is not a change made elsewhere. *renamed(value)* is
        the value with the new names."""
        for kept in (self._boxes_read, self._boxes_told):
            if kept and kept.get(field_id):
                kept[field_id] = renamed(kept[field_id])

    def _ownStored(self, sent: dict) -> None:
        """DP-7941. *sent* is stored now, from here: a box typed in again
        meanwhile was not changed elsewhere."""
        for field_id in set(sent) & set(self._pending):
            self._boxRead(field_id, sent[field_id])

    def _typedClashes(self) -> list:
        """A sentence for each box to be stored over a value that came from
        elsewhere since; none for one said already."""
        from .save_refusal import _title

        read = self._boxes_read or {}
        typed = {field_id: value for field_id, value in self._pending.items()
                 if field_id in read and field_id in self._editors
                 and self._editors[field_id].applies()}
        if not typed:
            return []
        try:
            stored = self._client.field_values(tuple(typed))
        except Exception:                                    # noqa: BLE001
            return []
        said = []
        for field_id, here in typed.items():
            if field_id not in stored:
                continue
            there = _raw(stored[field_id])
            if _alike(there, read[field_id]) or _alike(there, here):
                continue
            if (field_id in self._boxes_told
                    and _alike(self._boxes_told[field_id], there)):
                continue
            self._boxes_told[field_id] = there
            name = _title(self._client, field_id)
            words = [self._typedWords(field_id, one) for one in (there, here)]
            said.append(
                self.tr('%1 was changed elsewhere (%2 there, %3 here).'
                        ).replace('%1', name).replace('%2', words[0]
                                                      ).replace('%3', words[1])
                if all(words) else
                self.tr('%1 was changed elsewhere and here.'
                        ).replace('%1', name))
        return said

    def _typedWords(self, field_id: str, value) -> str:
        """*value* as its box shows it, '' when it has no short form."""
        from .field_widgets import _is_length

        value = _raw(value)
        if isinstance(value, bool):
            return self.tr('on') if value else self.tr('off')
        if value in (None, ''):
            return self.tr('no value')
        descriptor = getattr(self._editors.get(field_id), 'descriptor', None)
        if descriptor is not None and _is_length(descriptor):
            try:
                return display_unit.typed_length(float(value))
            except (TypeError, ValueError):
                pass
        text = (humanise_option(str(value))
                if str(value) in (getattr(descriptor, 'enum', None) or ())
                else f'{value:g}' if isinstance(value, float)
                else str(value))
        return text if len(text) <= _LONGEST and text[:1] not in '[{' else ''
