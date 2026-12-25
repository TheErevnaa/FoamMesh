"""What a layout holds, read without leaving its cells known to PySide.

``layout.itemAt(index)`` gives a ``QLayoutItem`` that PySide keeps by its
address for as long as the layout lives. When a widget leaves the layout Qt
deletes its cell and PySide does not hear of it: the address stays taken, and
the next thing made there (a tree row) is taken for the dead cell. Deleting
that row then ended the program with an access violation (DP-7790, DP-7911).

So a layout is read with the functions here instead. PySide comes to know a
layout's cells in two more ways, and both are closed here as well:

- a layout put into another one after it was filled: PySide reads its cells
  then. Importing this module makes ``addLayout`` and ``insertLayout`` forget
  them again (`_forgetting`).
- a Python ``itemAt`` in a layout class: Qt itself calls it for every cell,
  each time it lays the widgets out, and only a ``takeAt`` in Python as well
  tells PySide when a cell goes. `SheetForm` offers its own reading as a
  property, which Qt does not take for its own method.
"""
from __future__ import annotations

from functools import wraps

import shiboken6
from PySide6.QtWidgets import (
    QBoxLayout, QFormLayout, QGridLayout, QLayout, QStackedLayout, QWidget,
    QWidgetItem)

#: Qt's own layouts; any other one here is written in Python.
_QT_KINDS = (QBoxLayout, QGridLayout, QFormLayout, QStackedLayout)


def let_go(item) -> None:
    """Make PySide forget a cell that Qt made; what Python made is heard of."""
    if (item is not None and not isinstance(item, QLayout)
            and shiboken6.isValid(item)
            and not shiboken6.createdByPython(item)):
        shiboken6.invalidate(item)


def _nested_in(layout: QLayout) -> list[QLayout]:
    return [child for child in layout.children() if isinstance(child, QLayout)]


def _widget_at(layout: QLayout, *place) -> QWidget | None:
    """The widget Qt has at *place*, its cell forgotten again. Not for the
    place of a nested layout: PySide would read that one's cells."""
    for kind in _QT_KINDS:
        if isinstance(layout, kind):
            item = kind.itemAt(layout, *place)
            widget = None if item is None else item.widget()
            let_go(item)
            return widget
    # Written in Python: it holds its cells itself, and they are heard of.
    item = layout.itemAt(*place)
    return None if item is None else item.widget()


class Cell:
    """What stands at one place of a layout: a widget, a layout or a space."""

    __slots__ = ('_held',)

    def __init__(self, held=None):
        self._held = held

    def widget(self) -> QWidget | None:
        return self._held if isinstance(self._held, QWidget) else None

    def layout(self) -> QLayout | None:
        return self._held if isinstance(self._held, QLayout) else None

    def isSpace(self) -> bool:
        return self._held is None

    def item(self):
        """A layout item of its own for the sizes, None for a space."""
        if isinstance(self._held, QWidget):
            return QWidgetItem(self._held)
        return self._held


def _held_in(layout: QLayout) -> list:
    """The widgets and layouts that may stand directly in *layout*."""
    host = layout.parentWidget()
    return [child for child in (() if host is None else host.children())
            if isinstance(child, QWidget)] + _nested_in(layout)


def cells(layout: QLayout) -> list[Cell]:
    """The cells of *layout*, in order."""
    held = [None] * layout.count()
    for thing in _held_in(layout):
        index = layout.indexOf(thing)
        if index >= 0:
            held[index] = thing
    if layout.parentWidget() is None:
        # On no widget yet: its widgets are nobody's children.
        held = [_widget_at(layout, index) if thing is None else thing
                for index, thing in enumerate(held)]
    return [Cell(thing) for thing in held]


def widgets_in(layout: QLayout) -> list[tuple[int, QWidget]]:
    """``(index, widget)`` of the widgets directly in *layout*, in order."""
    host = layout.parentWidget()
    if host is None:
        return []
    found = [(layout.indexOf(child), child) for child in host.children()
             if isinstance(child, QWidget)]
    return sorted(((index, child) for index, child in found if index >= 0),
                  key=lambda pair: pair[0])


def form_rows(form) -> list[dict]:
    """``{role: widget or layout}`` of each row of a ``QFormLayout``, or of a
    form that keeps its own rows (``SheetForm.rowMembers``)."""
    own = getattr(form, 'rowMembers', None)
    if own is not None:
        return own()
    rows = [{} for _ in range(form.rowCount())]
    for held in _held_in(form):
        number, role = (form.getLayoutPosition(held)
                        if isinstance(held, QLayout)
                        else form.getWidgetPosition(held))
        if number >= 0:
            rows[number][role] = held
            if role == QFormLayout.ItemRole.SpanningRole:
                # As `QFormLayout.itemAt` answers it.
                rows[number][QFormLayout.ItemRole.FieldRole] = held
    if form.parentWidget() is None:
        for number, row in enumerate(rows):
            for role in QFormLayout.ItemRole:
                if row.get(role) is None:
                    row[role] = _widget_at(form, number, role)
    return rows


def form_widgets(form, role) -> list[QWidget]:
    """The widgets in the *role* column of *form*, row by row."""
    return [row[role] for row in form_rows(form)
            if isinstance(row.get(role), QWidget)]


def _forget_cells(layout: QLayout) -> None:
    nested = _nested_in(layout)
    for inner in nested:
        _forget_cells(inner)
    if isinstance(layout, _QT_KINDS):
        taken = {layout.indexOf(inner) for inner in nested}
        for index in range(layout.count()):
            if index not in taken:
                _widget_at(layout, index)


def _own_layouts(layout: QLayout) -> list[QLayout]:
    """*layout* and what is nested in it, as far as written in Python."""
    found = [] if isinstance(layout, _QT_KINDS) else [layout]
    for nested in _nested_in(layout):
        found.extend(_own_layouts(nested))
    return found


def _emptied(layout: QLayout) -> list:
    return [layout.takeAt(0) for _ in range(layout.count())]


def _refill(layout: QLayout, items: list) -> None:
    for item in items:
        # Qt hands the widgets of a layout to its new host as it is put in.
        if isinstance(item, QLayout):
            layout.addChildLayout(item)
        elif item.widget() is not None:
            layout.addChildWidget(item.widget())
        layout.addItem(item)


def _forgetting(kind, name: str) -> None:
    """DP-7911. Let ``kind.name(...)`` forget the cells PySide reads when it
    takes in a layout that was filled before.

    A layout written in Python holds its cells itself and needs them, so it
    goes in empty and is filled again after.

    ``addLayout`` and ``insertLayout`` are not virtual, so Qt never calls
    what stands here; it is on the way of our own calls only.
    """
    own = kind.__dict__[name]
    if getattr(own, 'forgetsCells', False):
        return

    @wraps(own)
    def add(self, *args, **kwargs):
        given = [value for value in (*args, *kwargs.values())
                 if isinstance(value, QLayout)]
        held = [(layout, _emptied(layout)) for outer in given
                for layout in _own_layouts(outer) if layout.count()]
        try:
            answer = own(self, *args, **kwargs)
        finally:
            for layout, items in held:
                _refill(layout, items)
        for layout in given:
            _forget_cells(layout)
        return answer

    add.forgetsCells = True
    setattr(kind, name, add)


for _kind, _name in ((QBoxLayout, 'addLayout'), (QBoxLayout, 'insertLayout'),
                     (QGridLayout, 'addLayout')):
    _forgetting(_kind, _name)
