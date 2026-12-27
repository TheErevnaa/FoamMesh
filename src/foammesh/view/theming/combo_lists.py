"""An entry of a drop-down list can always be read (DP-9447).

One rule for every list of the program:

* the open menu is as wide as its longest entry, and stays on the screen;
* a closed list whose chosen entry is cut shows it whole in the tooltip;
* a list that shares a row with buttons or a search box takes the room the
  row has for its longest entry.
"""
from __future__ import annotations

from PySide6.QtCore import QEvent, QObject, QTimer
from PySide6.QtWidgets import (QComboBox, QHBoxLayout, QLabel, QLayout,
                               QStyle, QStyleOptionComboBox, QToolTip, QWidget)
from shiboken6 import isValid

from foammesh.support.weak_slot import weak_slot
from foammesh.view import app_events
from foammesh.view.theming.list_rows import STACKED, width_needed
from widgets.layout_widgets import cells, widgets_in

_POPUP = 'QComboBoxPrivateContainer'
_OWN_MINIMUM = 'foammeshListOwnMinimum'
_installed = None


def is_cut(combo: QComboBox) -> bool:
    """Whether the chosen entry is wider than the closed box shows."""
    if combo.isEditable() or not combo.currentText():
        return False
    option = QStyleOptionComboBox()
    combo.initStyleOption(option)
    room = combo.style().subControlRect(
        QStyle.ComplexControl.CC_ComboBox, option,
        QStyle.SubControl.SC_ComboBoxEditField, combo).width()
    if not option.currentIcon.isNull():
        room -= option.iconSize.width() + 4
    return combo.fontMetrics().horizontalAdvance(combo.currentText()) > room


def widen_menu(popup: QWidget) -> None:
    """Make the open menu as wide as its longest entry, on the screen."""
    combo = popup.parentWidget()
    if not isinstance(combo, QComboBox):
        return
    view = combo.view()
    entries = view.sizeHintForColumn(combo.modelColumn())
    if entries <= 0:
        return
    bar = view.verticalScrollBar()
    need = entries + popup.width() - view.viewport().width()
    if bar.maximum() > 0 and not bar.isVisible():
        need += bar.sizeHint().width()
    screen = combo.screen().availableGeometry()
    width = min(max(popup.width(), need), screen.width())
    if width == popup.width():
        return
    left = max(screen.left(), min(popup.x(), screen.right() - width + 1))
    popup.setGeometry(left, popup.y(), width, popup.height())


class _Lists(QObject):
    """The handler on the application's shared event filter."""

    def handle(self, watched, event) -> bool:
        if event.type() == QEvent.Type.Show:
            if watched.metaObject().className() == _POPUP:
                widen_menu(watched)
            return False
        if isinstance(watched, QComboBox) and is_cut(watched):
            text = watched.currentText()
            said = watched.toolTip()
            if text not in said:
                whole = text + (chr(10) * 2 + said if said else '')
                QToolTip.showText(event.globalPos(), whole, watched)
                return True
        return False


def install(application) -> None:
    """Keep the rule for every list the application shows."""
    global _installed
    if not isinstance(application, QObject):
        return                  # a stand-in that a start-up test passes
    if _installed is not None and isValid(_installed):
        return
    _installed = _Lists()
    app_events.watch(application, _installed.handle,
                     QEvent.Type.Show, QEvent.Type.ToolTip)


def _layout_of(widget: QWidget, layout: QLayout | None) -> QLayout | None:
    """The layout, *layout* or one nested in it, that holds *widget*."""
    if layout is None:
        return None
    for cell in cells(layout):
        if cell.widget() is widget:
            return layout
        if cell.layout() is not None:
            found = _layout_of(widget, cell.layout())
            if found is not None:
                return found
    return None


def _room_for(combo: QComboBox) -> int | None:
    """The width the row of *combo* can give it; ``None`` when it is in no
    row of its own kind (a form field has its own rule, DP-9051)."""
    from foammesh.view.theming.metrics import UNIT_LABEL_NAME
    from foammesh.view.main_window.flow_layout import FlowLayout
    from widgets.fit_to_text import FlowLayout as ButtonFlow

    host = combo.parentWidget()
    if host is None or host.property(STACKED) is not None or any(
            child.objectName() == UNIT_LABEL_NAME
            for child in host.findChildren(QLabel)
            if child.parentWidget() is host):
        return None
    row = _layout_of(combo, host.layout())
    if isinstance(row, (FlowLayout, ButtonFlow)):
        # The others move down a line when the list takes the width.
        return row.geometry().width()
    if not isinstance(row, QHBoxLayout):
        return None
    others = 0
    for _index, other in widgets_in(row):
        if other is not None and other is not combo and not other.isHidden():
            others += other.minimumSizeHint().width() + max(row.spacing(), 0)
    return row.geometry().width() - others


class _Room(QObject):
    """Give the lists of one widget the room again when it changes size."""

    def __init__(self, host: QWidget) -> None:
        super().__init__(host)
        self._host = host
        self._pending = False
        host.installEventFilter(self)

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
        if not isValid(self._host):
            return
        for combo in self._host.findChildren(QComboBox):
            if combo.parentWidget() is self._host:
                _take_room(combo)


def _take_room(combo: QComboBox) -> None:
    room = _room_for(combo)
    if room is None or room <= 0:
        return
    own = combo.property(_OWN_MINIMUM)
    if own is None:
        own = combo.minimumWidth()
        combo.setProperty(_OWN_MINIMUM, own)
    wanted = min(width_needed(combo), room)
    minimum = wanted if wanted > combo.sizeHint().width() else int(own)
    if combo.minimumWidth() != minimum:
        combo.setMinimumWidth(minimum)


def give_lists_room(root: QWidget) -> None:
    """Keep the row rule for every list under *root*."""
    for combo in root.findChildren(QComboBox):
        host = combo.parentWidget()
        if host is None:
            continue
        keeper = next((c for c in host.children() if isinstance(c, _Room)),
                      None)
        if keeper is None:
            keeper = _Room(host)
        keeper.schedule()
