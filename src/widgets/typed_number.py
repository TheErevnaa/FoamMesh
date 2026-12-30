#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""How a number a person types is read. Every number box goes through here.

DP-8926. Qt drops a key its own check refuses and keeps the rest, so ``0,4``
stored 4, ``1,5`` stored 15 and ``3a4`` stored 34, with nothing said. Now:

* A comma is a decimal point: ``0,4`` is 0.4 and ``1,5e-3`` is 0.0015.
* ``1,000.5`` is 1000.5 and ``1,000,000`` is a million: there the commas can
  only be groups. A whole-number box takes ``1,000`` and refuses ``1,5``.
* ``1,500`` in a decimal box can be either. It is not taken.
* Nothing is dropped to make a number of the rest: a text that is not one
  stays as typed until Enter or leaving; then the box shows the value it had
  before, with a note under it (``inline_error``) that says why.

The language of the PC has no part in it.

* :func:`point_form`, :func:`read_number` -- the rule for a text.
* :class:`TypedNumber` -- a mixin before a Qt spin box.
* :class:`NumberEdit` -- a line that holds one number.
"""
from __future__ import annotations

import re

from PySide6.QtCore import QEvent, QLocale, QObject, Qt, QTimer
from PySide6.QtGui import QKeySequence, QValidator
from PySide6.QtWidgets import (
    QAbstractSpinBox, QApplication, QDialogButtonBox, QLineEdit, QPushButton,
    QSpinBox)
from shiboken6 import isValid

_NUMBER = re.compile(r'[-+]?([0-9]+\.?[0-9]*|\.[0-9]+)([eE][-+]?[0-9]+)?')
_NUMBER_BEGUN = re.compile(r'[-+]?[0-9]*\.?[0-9]*([eE][-+]?[0-9]*)?')
_WHOLE = re.compile(r'[-+]?[0-9]+')
_WHOLE_BEGUN = re.compile(r'[-+]?[0-9]*')
#: One number with a comma in it, also inside an expression.
_WITH_COMMA = re.compile(r'[0-9.,]*,[0-9.,]*')
_GROUPS = re.compile(r'[1-9][0-9]{0,2}(,[0-9]{3})+')
_GROUPS_BEGUN = re.compile(r'[1-9][0-9]{0,2}(,[0-9]{3})*,[0-9]{0,2}')
_POINT_GROUPS = re.compile(r'[1-9][0-9]{0,2}(\.[0-9]{3})+,[0-9]+')

#: What a text is: a value the box takes; nothing; a start that may still
#: become one; a number below the range (more digits may bring it in);
#: something no further typing at the end is expected to mend.
TAKEN, EMPTY, BEGUN, BELOW, REFUSED = range(5)

_ENTER = (Qt.Key.Key_Return, Qt.Key.Key_Enter)
_FOR_A_MOMENT = (Qt.FocusReason.PopupFocusReason,
                 Qt.FocusReason.ActiveWindowFocusReason)
_State = QValidator.State


class NotTaken(ValueError):
    """The text is no number this rule takes; ``str()`` is one line on why."""

    def __init__(self, message: str, begun: bool = False):
        super().__init__(message)
        self.begun = begun


def point_form(text: str, whole: bool = False) -> str:
    """*text* with every number in it written with a point and no groups.

    A text without a comma comes back as it is. :class:`NotTaken`: a number in
    it can be read in two ways, or in none.
    """
    return _WITH_COMMA.sub(lambda found: _one(found.group(), whole), text)


def _one(number: str, whole: bool) -> str:
    front, point, rest = number.partition('.')
    if _GROUPS.fullmatch(front) and not (',' in rest or '.' in rest):
        if point or whole or front.count(',') > 1:
            return front.replace(',', '') + point + rest
    if whole:
        raise NotTaken(f'{number}: a whole number is needed',
                       begun=bool(_GROUPS_BEGUN.fullmatch(number)))
    if point or number.count(',') > 1:
        if _POINT_GROUPS.fullmatch(number):
            plain = number.replace('.', '').replace(',', '.')
            raise NotTaken(f'{number}: write {plain}')
        raise NotTaken(f'{number}: not a number',
                       begun=bool(_GROUPS_BEGUN.fullmatch(number)))
    units, _comma, decimals = number.partition(',')
    if units.strip('0') and len(decimals) == 3:
        point_one = f'{units}.{decimals}'.rstrip('0').rstrip('.')
        raise NotTaken(f'{number}: write {point_one} or {units}{decimals}')
    return f'{units}.{decimals}'


def judge(text: str, *, whole: bool = False, low=None, high=None):
    """``(what the text is, its value, why it is not taken)``."""
    bare = text.strip()
    if not bare:
        return EMPTY, None, ''
    try:
        plain = point_form(bare, whole)
    except NotTaken as error:
        return BEGUN if error.begun else REFUSED, None, str(error)
    if (_WHOLE if whole else _NUMBER).fullmatch(plain):
        value = int(plain) if whole else float(plain)
        if high is not None and value > high:
            return REFUSED, None, f'{bare} must be at most {high:.12g}'
        if low is not None and value < low:
            bound = ('more than 0' if 0 < low <= 1e-6
                     else f'at least {low:.12g}')
            return (REFUSED if plain[0] == '-' else BELOW, None,
                    f'{bare} must be {bound}')
        return TAKEN, value, ''
    if (_WHOLE_BEGUN if whole else _NUMBER_BEGUN).fullmatch(plain):
        return BEGUN, None, f'{bare}: not a number'
    if whole and _NUMBER_BEGUN.fullmatch(plain):
        return REFUSED, None, f'{bare}: a whole number is needed'
    return REFUSED, None, f'{bare}: not a number'


def read_number(text: str, whole: bool = False):
    """The number *text* says; ``ValueError`` (:class:`NotTaken`) if none."""
    standing, value, why = judge(str(text), whole=whole)
    if standing != TAKEN:
        raise NotTaken(why or 'Enter a number')
    return value


#: DP-8952. Buttons that take back or leave; they act whatever is typed.
_LEAVES = ('close', 'back', 'dismiss', 'hide', 'stop', 'not now',
           'keep waiting')
_Role = QDialogButtonBox.ButtonRole


def _waits_for_a_number(button) -> bool:
    """Whether *button* starts something or closes with OK or Apply. A tab, a
    tool button, a fold and a switch do not, nor does Cancel or Close."""
    if not isinstance(button, QPushButton) or button.isCheckable():
        return False
    box = button.parent()
    if isinstance(box, QDialogButtonBox) and box.buttonRole(button) in (
            _Role.RejectRole, _Role.HelpRole, _Role.DestructiveRole):
        return False
    text = button.text().replace('&', '').strip().lower()
    return text not in _LEAVES and not text.startswith('cancel')


class _OnePress(QObject):
    """Takes the press that is on its way to a button, and only that one."""

    def __init__(self, button):
        super().__init__(button)
        button.installEventFilter(self)
        # Qt hands the press over before anything else is done.
        QTimer.singleShot(0, self._over)

    def _over(self) -> None:
        if isValid(self):
            self.parent().removeEventFilter(self)
            self.deleteLater()

    def eventFilter(self, watched, event) -> bool:   # noqa: N802
        if event.type() != QEvent.Type.MouseButtonPress:
            return False
        watched.removeEventFilter(self)
        event.accept()
        return True


def hold_press() -> None:
    """DP-8952. A text was not taken as its box was left. The button that has
    the focus now is about to get the press that took it, and would act with
    the former number: it does not get it. The person presses again."""
    if _waits_for_a_number(QApplication.focusWidget()):
        _OnePress(QApplication.focusWidget())


def key_waits(event) -> bool:
    """DP-8952. Whether *event*, a ``ShortcutOverride``, is of a key that saves
    or starts something, and no character of the text being typed."""
    plain = event.text().isprintable() and event.text()
    if plain and not event.modifiers() & (
            Qt.KeyboardModifier.ControlModifier
            | Qt.KeyboardModifier.AltModifier):
        return False
    from foammesh.view.main_window.shortcut_registry import REGISTRY
    return REGISTRY.startsSomething(QKeySequence(event.keyCombination()))


class _Keys(QObject):
    """DP-8952. A key that saves or starts something waits as well, while the
    text of the box with the focus is not taken."""

    _one = None

    @classmethod
    def one(cls):
        if cls._one is None or not isValid(cls._one):
            cls._one = cls()
        return cls._one

    def eventFilter(self, box, event) -> bool:       # noqa: N802
        if event.type() != QEvent.Type.ShortcutOverride:
            return False
        why = box._refusal()
        if not key_waits(event):
            return False
        if not why:
            box._leaveEmpty()       # what is saved is what the box will show
            return False
        box._tell(why)
        event.accept()          # it comes to the box as a key, which drops it
        return True


class _Telling:
    """The note under a box whose text was not taken."""

    _told = False

    def _refusal(self) -> str:
        """Why the text would not be taken now, or ``''``."""
        raise NotImplementedError

    def _leaveEmpty(self) -> None:                   # noqa: N802
        """Typing is over: say what an empty text stands for."""

    def _watchKeys(self, watch: bool) -> None:       # noqa: N802
        self.removeEventFilter(_Keys.one())
        if watch:
            self.installEventFilter(_Keys.one())

    def _named(self, why: str) -> str:
        """DP-9073. In a row's form the box may be scrolled out of sight, so
        the words say which one they are about."""
        parent = self.parentWidget()
        while parent is not None and not getattr(parent, 'namesRefusals', False):
            parent = parent.parentWidget()
        name = self.accessibleName()
        return f'{name}: {why}' if parent is not None and name else why

    def _tell(self, why: str) -> None:
        from foammesh.view import inline_error
        why = self._named(why)
        inline_error.set_invalid(self, why)
        self._told = True

    def _untell(self) -> None:
        """Take away the note this class wrote, never one of the page's."""
        if self._told:
            from foammesh.view import inline_error
            self._told = False
            inline_error.clear_invalid(self)


class TypedNumber(_Telling):
    """A spin box that reads what is typed by the rule above.

    A mixin before ``QSpinBox`` or ``QDoubleSpinBox``. Qt's own check is never
    asked: it drops keys. A text that is not taken stays while it is typed,
    the value being the one from before the typing, and is gone on Enter or
    on leaving.

    DP-9486/9543. So does an empty text: emptied one key at a time, 250 left
    a 2 behind. A box with a word for "not set" takes the word on leaving.
    """

    #: The value before the person began to type.
    _former = None
    #: False for a box that writes its own note while it is typed in.
    _tellsWhileTyping = True

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.setLocale(QLocale.c())     # numbers are written with a point
        self.lineEdit().textChanged.connect(self._onText)

    # -- reading ------------------------------------------------------------- #

    def _wholeOnly(self) -> bool:                    # noqa: N802
        return isinstance(self, QSpinBox) or not self.decimals()

    def _plain(self, text: str) -> str:
        """The text in point form; a word that stands for a value stays."""
        text = text.removeprefix(self.prefix()).removesuffix(self.suffix())
        if text == self.specialValueText():
            return text
        return point_form(text, self._wholeOnly())

    def _wordBegun(self, text: str) -> bool:         # noqa: N802
        return bool(text) and self.specialValueText().lower().startswith(
            text.lower())

    def _judge(self, text: str):
        """``(standing, why)`` of a text the box does not accept."""
        # A word stands on the minimum; the range begins one step above it.
        low = self.minimum()
        if self.specialValueText():
            low += 1 if self._wholeOnly() else 10 ** -self.decimals()
        standing, _value, why = judge(
            text, whole=self._wholeOnly(), low=low, high=self.maximum())
        if standing == REFUSED and self._wordBegun(text.strip()):
            return BEGUN, why
        if standing == TAKEN:       # a subclass has its own reason
            return BEGUN, f'{text.strip()}: not a number'
        return standing, why

    def _standing(self, text: str):
        if self.validate(text, len(text))[0] == _State.Acceptable:
            return TAKEN, ''
        if not text.strip():
            return EMPTY, ''
        return self._judge(text)

    def _numberState(self, text: str, position: int):  # noqa: N802
        """Acceptable or not yet; never Invalid, which would drop the key."""
        bare = text.strip()
        special = self.specialValueText()
        good = bool(special) and bare.lower() == special.lower()
        if not good and bare:
            good = judge(bare, whole=self._wholeOnly(), low=self.minimum(),
                         high=self.maximum())[0] == TAKEN
        return (_State.Acceptable if good else _State.Intermediate,
                text, position)

    def _numberValue(self, text: str):               # noqa: N802
        bare = text.strip()
        special = self.specialValueText()
        if special and bare.lower() == special.lower():
            return self.minimum()
        try:
            return read_number(bare, self._wholeOnly())
        except NotTaken:
            return self.value()

    def validate(self, text: str, position: int):
        try:
            plain = self._plain(text)
        except NotTaken:
            return _State.Intermediate, text, position
        return self._numberState(plain, position)[0], text, position

    def valueFromText(self, text: str):              # noqa: N802
        try:
            return self._numberValue(self._plain(text))
        except NotTaken:
            return self.value()

    def _textOf(self, value) -> str:                 # noqa: N802
        special = self.specialValueText()
        if special and value == self.minimum():
            return special
        return self.prefix() + self.textFromValue(value) + self.suffix()

    def fixup(self, text: str) -> str:
        """Qt asks when typing is over and the text is not accepted."""
        if self._standing(text)[0] == EMPTY:
            self._keepFormer()
            return self.specialValueText() or self._textOf(self.value())
        why = self._refusal(text)
        if not why:
            return text
        self._keepFormer()
        return self._textOf(self.value())

    def _leaveEmpty(self) -> None:                   # noqa: N802
        if self._standing(self.lineEdit().text())[0] == EMPTY:
            self.interpretText()

    def _refusal(self, text=None) -> str:
        """Why the text is not taken now that typing is over, or ``''``."""
        standing, why = self._standing(
            self.lineEdit().text() if text is None else text)
        nearest = QAbstractSpinBox.CorrectionMode.CorrectToNearestValue
        if standing in (TAKEN, EMPTY) or (
                standing == BELOW and self.correctionMode() == nearest):
            return ''               # Qt goes to the end of the range
        return why

    # -- the value from before the typing ------------------------------------ #

    def _settle(self) -> None:
        self._former = self.value()

    def setValue(self, value) -> None:               # noqa: N802
        super().setValue(value)
        if not self.lineEdit().isModified():
            self._settle()

    def _keepFormer(self) -> None:                   # noqa: N802
        """Take back what the first digits of the text had stored."""
        if self._former is None or self._former == self.value():
            return
        text, position = self.lineEdit().text(), self.lineEdit().cursorPosition()
        super().setValue(self._former)
        self._putBack(self.lineEdit(), text, position)

    @staticmethod
    def _putBack(edit, text: str, position: int) -> None:    # noqa: N802
        """The text as it was typed, with nobody told of a change."""
        blocked = edit.blockSignals(True)
        edit.setText(text)
        edit.setCursorPosition(position)
        edit.setModified(True)
        edit.blockSignals(blocked)

    # -- the person ---------------------------------------------------------- #

    def _onText(self, text: str) -> None:            # noqa: N802
        standing, why = self._standing(text)
        if standing == REFUSED:
            self._keepFormer()
            if self._tellsWhileTyping:
                self._tell(why)
        else:
            if standing == EMPTY:
                self._keepFormer()
            self._untell()

    def _over(self, why: str) -> None:
        self._settle()
        if why:
            self._tell(why)
            hold_press()
        else:
            self._untell()

    def interpretText(self) -> None:                 # noqa: N802
        why = self._refusal()
        super().interpretText()
        self._over(why)

    def stepBy(self, steps: int) -> None:            # noqa: N802
        super().stepBy(steps)
        self._over('')

    def focusInEvent(self, event) -> None:           # noqa: N802
        if not self.lineEdit().isModified():
            self._settle()
        self._watchKeys(True)
        super().focusInEvent(event)

    def focusOutEvent(self, event) -> None:          # noqa: N802
        why = self._refusal()
        self._watchKeys(False)
        self._leaveEmpty()
        super().focusOutEvent(event)
        if why or event.reason() not in _FOR_A_MOMENT:
            self._over(why)

    def keyPressEvent(self, event) -> None:          # noqa: N802
        if event.key() not in _ENTER:
            super().keyPressEvent(event)
            return
        why = self._refusal()
        super().keyPressEvent(event)
        self._over(why)
        if why:
            event.accept()      # the dialog's OK would take the former value


class NumberValidator(QValidator):
    """Says whether a line holds a number; never drops a key."""

    def __init__(self, parent=None, *, low=None, high=None, whole=False,
                 empty_ok=False):
        super().__init__(parent)
        self.low, self.high = low, high
        self.whole, self.empty_ok = whole, empty_ok

    def bottom(self):
        return self.low

    def top(self):
        return self.high

    def judge(self, text: str):
        return judge(text, whole=self.whole, low=self.low, high=self.high)

    def validate(self, text: str, position: int):
        standing = self.judge(text)[0]
        # With a comma it is a number still to be written with a point.
        good = (standing == TAKEN and ',' not in text
                or standing == EMPTY and self.empty_ok)
        return (_State.Acceptable if good else _State.Intermediate,
                text, position)

    def fixup(self, text: str) -> str:
        if self.judge(text)[0] != TAKEN:
            return text
        return point_form(text, self.whole)


class NumberEdit(_Telling, QLineEdit):
    """A line that holds one number, read by the rule above.

    ``text()`` is the number written with a point once Enter is pressed or
    the line is left; a text that is not taken gives way to the former one.
    """

    def __init__(self, *args, low=None, high=None, whole=False,
                 empty_ok=False, **kwargs):
        super().__init__(*args, **kwargs)
        self._former = super().text()
        self.setNumbers(low, high, whole=whole, empty_ok=empty_ok)
        self.textChanged.connect(self._onText)

    def setNumbers(self, low=None, high=None, *, whole=False,  # noqa: N802
                   empty_ok=False) -> None:
        """Which numbers the line takes."""
        self.setValidator(NumberValidator(      # DP-6407: goes with the box
            self, low=low, high=high, whole=whole, empty_ok=empty_ok))

    def setText(self, text: str) -> None:            # noqa: N802
        self._former = text
        super().setText(text)

    def clear(self) -> None:
        self._former = ''
        super().clear()

    def _onText(self, text: str) -> None:            # noqa: N802
        standing, _value, why = self.validator().judge(text)
        if standing == REFUSED and text != self._former:
            self._tell(why)
        else:
            self._untell()

    def _refusal(self) -> str:
        text = self.text()
        if text == self._former:
            return ''
        standing, _value, why = self.validator().judge(text)
        return '' if standing in (EMPTY, TAKEN) else why

    def finishTyping(self) -> str:                   # noqa: N802
        """Write the number with a point, or put the former text back and
        answer why the typed one is not taken."""
        text = self.text()
        if text == self._former or not text.strip():
            return ''
        if why := self._refusal():
            super().setText(self._former)
            return why
        plain = point_form(text, self.validator().whole)
        if plain != text:
            super().setText(plain)
        self._former = plain
        return ''

    def focusInEvent(self, event) -> None:           # noqa: N802
        self._watchKeys(True)
        super().focusInEvent(event)

    def focusOutEvent(self, event) -> None:          # noqa: N802
        self._watchKeys(False)
        if event.reason() in _FOR_A_MOMENT:
            super().focusOutEvent(event)
            return
        why = self.finishTyping()
        super().focusOutEvent(event)
        if why:
            self._tell(why)
            hold_press()

    def keyPressEvent(self, event) -> None:          # noqa: N802
        if event.key() not in _ENTER:
            super().keyPressEvent(event)
            return
        why = self.finishTyping()
        super().keyPressEvent(event)
        if why:
            self._tell(why)
            event.accept()      # the dialog's OK would take the former value


__all__ = ['BEGUN', 'BELOW', 'EMPTY', 'REFUSED', 'TAKEN', 'NotTaken',
           'NumberEdit', 'NumberValidator', 'TypedNumber', 'hold_press',
           'judge', 'key_waits', 'point_form', 'read_number']
