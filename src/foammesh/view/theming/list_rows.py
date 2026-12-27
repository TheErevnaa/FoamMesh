"""A long list gets its label on the line above (DP-9051).

The user's decision of 27 December 2026: a drop-down list without a unit
whose longest entry does not fit beside its label takes the full width of the
row, under its label. One rule for every form of the settings column, decided
from the width the entries need, so no page names its lists.
"""
from __future__ import annotations

from PySide6.QtCore import QEvent, QObject, QRect, QTimer
from PySide6.QtWidgets import (QBoxLayout, QComboBox, QFormLayout, QLabel,
                               QPushButton, QStyle, QStyleOptionComboBox,
                               QToolButton, QWidget)
from shiboken6 import isValid
from widgets.layout_widgets import form_rows

from foammesh.support.weak_slot import weak_slot

#: Set on a list (or its cell) while it is on a line of its own.
STACKED = 'foammeshListStacked'
#: The gap of a cell's own layout, kept while its buttons are under the list.
_GAP = 'foammeshListGap'
_UNLIMITED = 16777215
#: What `_ComboElider` keeps free of the edit field's width.
_ELIDE_MARGIN = 4


def list_of(field) -> QComboBox | None:
    """The drop-down list a form field is, or is the one field of its cell."""
    from foammesh.view.theming.metrics import UNIT_LABEL_NAME

    if isinstance(field, QComboBox):
        return field
    if field is None:
        return None
    lists = [c for c in field.children() if isinstance(c, QComboBox)]
    if len(lists) != 1:
        return None
    if any(c.objectName() == UNIT_LABEL_NAME and c.text()
           for c in field.children() if isinstance(c, QLabel)):
        return None
    return lists[0]


def width_needed(combo: QComboBox) -> int:
    """The width at which the longest entry of *combo* is not cut."""
    option = QStyleOptionComboBox()
    combo.initStyleOption(option)
    option.rect = QRect(0, 0, 400, combo.sizeHint().height())
    room = combo.style().subControlRect(
        QStyle.ComplexControl.CC_ComboBox, option,
        QStyle.SubControl.SC_ComboBoxEditField, combo).width()
    longest = max((combo.fontMetrics().horizontalAdvance(combo.itemText(i))
                   for i in range(combo.count())), default=0)
    return longest + 400 - room + _ELIDE_MARGIN


class _ListStacker(QObject):
    """Decide each list row of one form again when the form's room changes."""

    def __init__(self, form) -> None:
        super().__init__(form)
        self._form = form
        self._pending = False
        self._policy = None
        form.parentWidget().installEventFilter(self)

    def eventFilter(self, watched, event):               # noqa: N802
        if event.type() in (QEvent.Type.Resize, QEvent.Type.LayoutRequest,
                            QEvent.Type.Show):
            self.schedule()
        return False

    def schedule(self) -> None:
        if not self._pending:
            self._pending = True
            QTimer.singleShot(0, self, weak_slot(self.run))

    def run(self) -> None:
        self._pending = False
        form = self._form
        if not isValid(form) or form.parentWidget() is None:
            return
        host = form.parentWidget()
        width = form.geometry().width() or host.contentsRect().width()
        rows = []
        labels = 0
        for row, members in enumerate(form_rows(form)):
            label = members.get(QFormLayout.ItemRole.LabelRole)
            field = members.get(QFormLayout.ItemRole.FieldRole)
            if not isinstance(label, QWidget) \
                    or not isinstance(field, QWidget):
                continue
            labels = max(labels,
                         label.minimumWidth() or label.sizeHint().width())
            rows.append((row, field))
        if hasattr(form, 'labelWidth'):
            # The sheet's column is shared by every form of the page.
            labels = max(labels, form.labelWidth())
        gap = max(form.horizontalSpacing(), 0)
        beside = width - labels - gap
        stacked_any = False
        for row, field in rows:
            combo = list_of(field)
            if combo is None or field.isHidden():
                continue
            marks, buttons = _beside_the_list(field, combo)
            need = width_needed(combo) + marks
            stacked = need + buttons > beside
            stacked_any = stacked_any or stacked
            self._apply(row, field, combo, stacked, width - labels,
                        below=stacked and need + buttons > width)
        if isinstance(form, QFormLayout):
            if stacked_any and self._policy is None:
                self._policy = form.rowWrapPolicy()
                form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)

    def _apply(self, row, field, combo, stacked, too_wide, *, below) -> None:
        form = self._form
        layout = field.layout() if field is not combo else None
        if isinstance(layout, QBoxLayout) and any(
                isinstance(c, (QPushButton, QToolButton))
                for c in field.children()):
            # Too long even for the row beside its buttons (and the reset
            # arrow): they go under the list.
            direction = (QBoxLayout.Direction.TopToBottom if below
                         else QBoxLayout.Direction.LeftToRight)
            if layout.direction() != direction:
                # Under the list they follow it closely, so that the step
                # still fits its sheet; beside it, the row's own gap.
                if field.property(_GAP) is None:
                    field.setProperty(_GAP, layout.spacing())
                layout.setDirection(direction)
                layout.setSpacing(0 if below else int(field.property(_GAP)))
        if bool(field.property(STACKED)) == stacked and (
                not stacked or isinstance(form, QFormLayout) is False):
            return
        was = bool(field.property(STACKED))
        field.setProperty(STACKED, stacked)
        if stacked:
            if not was:
                if combo.property('foammeshBesideWidth') is None:
                    combo.setProperty('foammeshBesideWidth',
                                      combo.maximumWidth())
                combo.setMaximumWidth(_UNLIMITED)
        else:
            combo.setMaximumWidth(int(combo.property('foammeshBesideWidth')))
        if isinstance(form, QFormLayout):
            # Qt wraps a row whose field cannot be as narrow as the room
            # beside the labels; it does not count the gap between them.
            minimum = too_wide + 1 if stacked else 0
            if field.minimumWidth() != minimum:
                field.setMinimumWidth(minimum)
        else:
            form.setRowStacked(row, stacked)


def _beside_the_list(field, combo) -> tuple[int, int]:
    """The width of the reset arrow and the ``*``, and of any buttons."""
    from foammesh.view.theming.metrics import UNIT_LABEL_NAME

    if field is combo:
        return 0, 0
    spacing = field.property(_GAP)
    if spacing is None:
        spacing = (field.layout().spacing()
                   if field.layout() is not None else 0)
    spacing = max(spacing, 0)
    marks = sum(c.sizeHint().width() for c in field.children()
                if isinstance(c, QToolButton)
                or (isinstance(c, QLabel)
                    and c.objectName() != UNIT_LABEL_NAME))
    buttons = sum(c.sizeHint().width() + spacing for c in field.children()
                  if isinstance(c, QPushButton))
    return (marks + spacing if marks else 0), buttons


def stack_long_lists(form) -> None:
    """Keep the rule on *form*; a form without rows or a widget is left."""
    if form is None or not hasattr(form, 'rowCount') \
            or form.parentWidget() is None:
        return
    stacker = next((c for c in form.children()
                    if isinstance(c, _ListStacker)), None)
    if stacker is None:
        stacker = _ListStacker(form)
    stacker.schedule()
