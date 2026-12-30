"""Enable and disable the entries of a combo box without a QStandardItem.

DP-1447. ``combo.model().item(i)`` hands Python a wrapper for a
``QStandardItem``.  That class is not a QObject, so nothing tells the wrapper
when the combo clears or rebuilds its entries; the stale wrapper stayed in
the binding's address map, and a later object allocated at the same address
was looked up as a ``QStandardItem`` -- ``combo.model()`` answered a
``QStandardItem`` and, at the end of the Gmsh guided walks, an event filter
was called with ``(QAbstractEventDispatcher, QStandardItem)`` (rc 139).  The
item's flags are the model's data in role ``UserRole - 1``, which needs no
item wrapper at all.
"""
from __future__ import annotations

from PySide6.QtCore import QEvent, QObject, Qt

#: The role a QStandardItem keeps its flags in.
FLAGS_ROLE = Qt.ItemDataRole.UserRole - 1


def set_item_enabled(combo, index: int, enabled: bool) -> None:
    """Enable or grey the entry *index* of *combo*."""
    model = combo.model()
    cell = model.index(index, 0)
    if not cell.isValid():
        return
    flags = model.flags(cell)
    flags = (flags | Qt.ItemFlag.ItemIsEnabled) if enabled else (
        flags & ~Qt.ItemFlag.ItemIsEnabled)
    model.setData(cell, int(flags.value), FLAGS_ROLE)


class GreyRows(QObject):
    """DP-9611. A press on a grey row of *combo*'s list chooses nothing.

    Qt closes the list and tells ``activated`` for the row that was current
    before it. The press ends here instead, and *say* is given the tip of the
    row, which is why it is grey.
    """

    _PRESSES = (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonRelease,
                QEvent.Type.MouseButtonDblClick)

    def __init__(self, combo, say):
        super().__init__(combo)
        self._combo = combo
        self._say = say
        combo.view().viewport().installEventFilter(self)

    def eventFilter(self, watched, event):
        if event.type() not in self._PRESSES:
            return False
        cell = self._combo.view().indexAt(event.position().toPoint())
        if not cell.isValid() or cell.flags() & Qt.ItemFlag.ItemIsEnabled:
            return False
        if event.type() == QEvent.Type.MouseButtonRelease:
            self._say(str(cell.data(Qt.ItemDataRole.ToolTipRole) or ''))
        return True


def item_enabled(combo, index: int) -> bool | None:
    """Whether the entry *index* can be picked; None when there is none."""
    model = combo.model()
    cell = model.index(index, 0)
    if not cell.isValid():
        return None
    return bool(model.flags(cell) & Qt.ItemFlag.ItemIsEnabled)
