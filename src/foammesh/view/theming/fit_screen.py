"""No dialog or pop-up stands taller or wider than the screen's free area.

DP-6589 (user, 2026-12-04). Preferences opened 1,060 px tall on a 1,080 px
screen: its OK / Apply / Cancel row sat behind the taskbar and could not be
reached. Nothing in the application looked at the screen before a dialog was
shown, so any dialog whose contents grew past the free area did the same.

One routine, for every top-level dialog, pop-up and tool window:

* a window no taller than 70 % of the free area (the screen less the
  taskbar), no wider than it, and standing inside it is left exactly as it is;
* a window that is taller or wider has its contents put in a scroll area,
  its button row kept in sight underneath, and opens at 70 % of the free
  height (user decision 2026-12-04); a tab widget keeps its tabs and scrolls
  each page;
* a window that hangs over an edge of the free area is moved inside it.

``install(application)`` watches every show; ``fit(window)`` is the same
routine for a caller that wants it at once.
"""
from __future__ import annotations

import weakref

from PySide6.QtCore import QEvent, QObject, QPoint, QRect, QSize, Qt, QTimer
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (
    QBoxLayout, QColorDialog, QDialog, QDialogButtonBox, QFileDialog, QFrame,
    QLayout, QMainWindow, QMenu, QMessageBox, QPushButton, QScrollArea,
    QSplashScreen, QTabWidget, QVBoxLayout, QWidget,
)

from foammesh.view import app_events
from widgets.layout_widgets import cells, let_go, widgets_in

#: The frame Windows draws round a dialog (sides and bottom, caption), used
#: until the window has been shown once and its real frame can be read.
FRAME_GUESS = QSize(16, 39)
#: The share of the free area's height a window may open at (user decision
#: 2026-12-04). Past it the body scrolls; the user may still drag it taller.
HEIGHT_SHARE = 0.70
#: A scrolled body is never squeezed below this.
BODY_MINIMUM = 80
SCROLL_NAME = 'fitScreenScroll'
BODY_NAME = 'fitScreenBody'
_FITTED = '_foammeshFitScreen'
_QT_MAXIMUM = 16777215


class FitScrollArea(QScrollArea):
    """A scroll area that asks for its contents' own size.

    A plain ``QScrollArea`` asks for a small fixed size, which would open a
    dialog short with room to spare. This one asks for what its body wants, so
    the window is as tall as before wherever the screen has the room.
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName(SCROLL_NAME)
        self.setWidgetResizable(True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.viewport().setAutoFillBackground(False)
        # Transparent and borderless by the theme (dialogs.qss.tmpl, DP-6660).

    def sizeHint(self) -> QSize:
        body = self.widget()
        if body is None:
            return super().sizeHint()
        frame = 2 * self.frameWidth()
        wanted = body.sizeHint().expandedTo(body.minimumSize())
        return wanted + QSize(frame, frame)

    def minimumSizeHint(self) -> QSize:
        body = self.widget()
        width = BODY_MINIMUM
        if body is not None:
            # The width is the body's: only the height is given up to the bar.
            width = max(body.minimumSizeHint().width(), body.minimumWidth())
            width = max(width, BODY_MINIMUM)
        return QSize(width, BODY_MINIMUM)


def available_geometry(window: QWidget) -> QRect:
    """The free area of the screen *window* is (or is about to be) on."""
    screen = None
    if window.isVisible() or window.testAttribute(Qt.WidgetAttribute.WA_Moved):
        centre = window.geometry().center()
        screen = QGuiApplication.screenAt(centre)
    if screen is None:
        parent = window.parentWidget()
        if parent is not None:
            screen = parent.window().screen()
    if screen is None:
        screen = window.screen() or QGuiApplication.primaryScreen()
    return screen.availableGeometry()


def open_height(area: QRect) -> int:
    """The tallest frame a window opens with on a screen with *area* free."""
    return int(area.height() * HEIGHT_SHARE)


def frame_extra(window: QWidget) -> QSize:
    """How much larger the window's frame is than its contents."""
    if window.windowFlags() & Qt.WindowType.FramelessWindowHint:
        return QSize(0, 0)
    kind = window.windowType()
    if kind in (Qt.WindowType.Popup, Qt.WindowType.ToolTip):
        return QSize(0, 0)
    frame, inner = window.frameGeometry(), window.geometry()
    extra = QSize(frame.width() - inner.width(), frame.height() - inner.height())
    if window.isVisible() and (extra.width() > 0 or extra.height() > 0):
        return extra
    return FRAME_GUESS


def concerns(widget) -> bool:
    """Whether *widget* is a window this routine looks after."""
    if not isinstance(widget, QWidget) or not widget.isWindow():
        return False
    if isinstance(widget, (QMainWindow, QMenu, QSplashScreen, QFileDialog,
                           QColorDialog)):
        return False                 # a menu scrolls itself; the rest resize
    if isinstance(widget, QDialog):
        return True
    return widget.windowType() in (Qt.WindowType.Popup, Qt.WindowType.Tool,
                                   Qt.WindowType.Dialog)


def _needed(window: QWidget, width: int | None = None) -> QSize:
    """The smallest contents size the window can be given.

    With wrapped text in it a layout's least height depends on its width, and
    its plain minimum is the height at some wider width: Preferences reported
    less than the 1,020 px it really needs at the 650 px it opens at. *width*
    asks for the height at that width.
    """
    size = window.minimumSizeHint().expandedTo(window.minimumSize())
    layout = window.layout()
    if layout is not None:
        size = size.expandedTo(layout.minimumSize())
        if width is not None and layout.hasHeightForWidth():
            at_width = layout.totalMinimumHeightForWidth(max(width, size.width()))
            size.setHeight(max(size.height(), at_width))
    return size


def _is_button_row(item) -> bool:
    widget = item.widget()
    if widget is None:
        inner = item.layout()
        if inner is None:
            return False
        found = False
        for child in cells(inner):
            if child.isSpace():
                continue
            if not isinstance(child.widget(), QPushButton):
                return False
            found = True
        return found
    if isinstance(widget, (QDialogButtonBox, QPushButton)):
        return True
    children = [child for child in widget.findChildren(QWidget)
                if child.parentWidget() is widget]
    return bool(children) and all(isinstance(child, QPushButton)
                                  for child in children)


def _scroll_tab_pages(tabs: QTabWidget) -> bool:
    """Put every page of *tabs* in its own scroll area; the tabs stay."""
    changed = False
    current = tabs.currentIndex()
    blocked = tabs.blockSignals(True)
    try:
        for index in range(tabs.count()):
            page = tabs.widget(index)
            if isinstance(page, QScrollArea):
                continue
            text, icon = tabs.tabText(index), tabs.tabIcon(index)
            tip, enabled = tabs.tabToolTip(index), tabs.isTabEnabled(index)
            visible = tabs.isTabVisible(index)
            tabs.removeTab(index)
            area = FitScrollArea(tabs)
            page.setAutoFillBackground(False)
            area.setWidget(page)
            tabs.insertTab(index, area, icon, text)
            tabs.setTabToolTip(index, tip)
            tabs.setTabEnabled(index, enabled)
            tabs.setTabVisible(index, visible)
            changed = True
        tabs.setCurrentIndex(current)
    finally:
        tabs.blockSignals(blocked)
    if changed:
        tabs.updateGeometry()        # the layout above holds the old height
    return changed


def _scroll_body(window: QWidget) -> bool:
    """Put the window's contents, less its button row, in a scroll area."""
    layout = window.layout()
    if layout is None or window.findChild(QScrollArea, SCROLL_NAME,
                                          Qt.FindChildOption.FindDirectChildrenOnly):
        return False
    area = FitScrollArea(window)
    body = QWidget()
    body.setObjectName(BODY_NAME)
    body.setAutoFillBackground(False)
    vertical = (isinstance(layout, QBoxLayout) and layout.direction() in (
        QBoxLayout.Direction.TopToBottom, QBoxLayout.Direction.BottomToTop))
    if not vertical:
        # A grid or a form: the whole of it scrolls.
        layout.setSizeConstraint(QLayout.SizeConstraint.SetDefaultConstraint)
        margins = layout.contentsMargins()
        layout.setContentsMargins(0, 0, 0, 0)
        body.setLayout(layout)
        area.setWidget(body)
        outer = QVBoxLayout(window)
        outer.setContentsMargins(margins)
        outer.addWidget(area)
        if window.isVisible():
            area.show()
        return True
    keep = layout.count()
    held = cells(layout)
    while keep > 0 and _is_button_row(held[keep - 1]):
        keep -= 1
    if keep == 0:
        area.deleteLater()
        body.deleteLater()
        return False
    inner = QVBoxLayout()
    inner.setContentsMargins(0, 0, 0, 0)
    inner.setSpacing(layout.spacing())
    stretches = [layout.stretch(index) for index in range(keep)]
    for stretch in stretches:
        item = layout.takeAt(0)
        inner.addItem(item)
        let_go(item)                 # DP-7911: the widget may leave later
        inner.setStretch(inner.count() - 1, stretch)
    body.setLayout(inner)            # takes the widgets with it
    area.setWidget(body)
    layout.setSizeConstraint(QLayout.SizeConstraint.SetDefaultConstraint)
    layout.insertWidget(0, area, 1)
    # DP-8027. In an open window a layout shows a new widget a turn later,
    # and a caller that scrolls to a line of the body found it hidden.
    if window.isVisible():
        area.show()
    return True


def make_scrollable(window: QWidget, room: QSize) -> bool:
    """Give *window* a scrolled body so that it can be made to fit *room*."""
    # DP-8027. A field that moves into the body loses the keyboard focus: an
    # open window gave it to the next button, which was Cancel.
    focus = window.focusWidget() if window.isVisible() else None
    changed = _make_scrollable(window, room)
    if changed and focus is not None and focus.isEnabled():
        focus.setFocus(Qt.FocusReason.OtherFocusReason)
    return changed


def _make_scrollable(window: QWidget, room: QSize) -> bool:
    changed = False
    layout = window.layout()
    # A message box has no tabs, and Qt takes its grid apart (DP-7775).
    if layout is not None and not isinstance(window, QMessageBox):
        for _index, tabs in widgets_in(layout):
            if isinstance(tabs, QTabWidget):
                changed = _scroll_tab_pages(tabs) or changed
    if changed:
        layout.setSizeConstraint(QLayout.SizeConstraint.SetDefaultConstraint)
        layout.invalidate()
        layout.activate()
        needed = _needed_after(window)
        if needed.height() <= room.height() and needed.width() <= room.width():
            return True
    return _scroll_body(window) or changed


def _needed_after(window: QWidget) -> QSize:
    layout = window.layout()
    if layout is not None:
        return layout.minimumSize()
    return window.minimumSizeHint()


def grow(window: QWidget) -> bool:
    """Give an open window the height its words need now. True if it changed.

    DP-8027. A line that gets longer while a dialog is open does not move the
    dialog's least size (wrapped text has none), and the rows above it were
    pressed together to a few pixels each. The window never gets smaller, and
    one that would not fit the screen scrolls, as :func:`fit` does it. One
    that scrolls already grows by what is out of view, as far as a window may
    open.
    """
    layout = window.layout()
    if layout is None or not window.isVisible():
        return False
    layout.activate()
    needed = _needed(window, window.width())
    out_of_view = max((body.verticalScrollBar().maximum()
                       for body in window.findChildren(FitScrollArea)
                       if body.isVisible()), default=0)
    if (needed.height() <= window.height()
            and needed.width() <= window.width() and not out_of_view):
        return False
    area = available_geometry(window)
    before = window.size()
    if area.isValid() and not area.isEmpty():
        room = _room(window, area, before.height())
        if needed.height() <= room.height() and needed.width() <= room.width():
            needed.setHeight(min(room.height(), max(
                needed.height(), before.height() + out_of_view)))
            window.resize(before.expandedTo(needed))
    fit(window, least=before.height())
    return window.size() != before


def _room(window: QWidget, area: QRect, least: int = 0) -> QSize:
    """The largest contents *window* may have: the height it may open with,
    or *least* where the screen has that."""
    extra = frame_extra(window)
    height = max(open_height(area) - extra.height(),
                 min(least, area.height() - extra.height()))
    return QSize(max(area.width() - extra.width(), BODY_MINIMUM),
                 max(height, BODY_MINIMUM))


def fit(window: QWidget, recentre: bool = False, least: int = 0) -> bool:
    """Make *window* fit the free area of its screen. True if it was changed.

    With *recentre*, a dialog that hangs over an edge goes back to the middle
    of its parent window rather than only as far as the edge: Qt centres a
    dialog on the height it has before its wrapped text is laid out, which put
    Preferences 170 px low and against the taskbar. A window of the height
    *least* is not made lower, if the screen has that height (DP-8027).
    """
    area = available_geometry(window)
    if not area.isValid() or area.isEmpty():
        return False
    extra = frame_extra(window)
    room = _room(window, area, least)
    shown = window.isVisible()
    resized = window.testAttribute(Qt.WidgetAttribute.WA_Resized)
    size = window.size() if (shown or resized) else window.sizeHint()
    size = size.expandedTo(_needed(window))
    needed = _needed(window, min(size.width(), room.width()))
    size = size.expandedTo(needed)
    too_large = size.height() > room.height() or size.width() > room.width()
    changed = False
    if too_large:
        natural = window.sizeHint().expandedTo(size)
        if needed.height() > room.height() or needed.width() > room.width():
            if make_scrollable(window, room):
                window.setProperty(_FITTED, True)
                # A fixed size was the contents' size; it is the screen's now.
                window.setMinimumSize(0, 0)
                window.setMaximumSize(_QT_MAXIMUM, _QT_MAXIMUM)
                layout = window.layout()
                if layout is not None:
                    layout.invalidate()
                    layout.activate()
                natural = natural.expandedTo(window.sizeHint())
        width, height = natural.width(), natural.height()
        if height > room.height() and window.property(_FITTED):
            # The vertical bar takes its width from the body: give it back.
            width += window.style().pixelMetric(
                window.style().PixelMetric.PM_ScrollBarExtent)
        target = QSize(min(width, room.width()), min(height, room.height()))
        window.setMaximumSize(
            max(window.maximumWidth(), target.width()),
            max(window.maximumHeight(), target.height()))
        if window.minimumWidth() > target.width():
            window.setMinimumWidth(target.width())
        if window.minimumHeight() > target.height():
            window.setMinimumHeight(target.height())
        window.resize(target)
        if (window.height() > room.height() or window.width() > room.width())                 and not window.property(_FITTED):
            # It would not go that small after all: scroll it and ask again.
            if make_scrollable(window, room):
                window.setProperty(_FITTED, True)
                window.setMinimumSize(0, 0)
                window.layout().invalidate()
                window.layout().activate()
                window.resize(target)
        size = target
        changed = True
    # Inside the free area: the frame's top-left, then the contents'.
    if shown:
        frame = window.frameGeometry()
    else:
        frame = QRect(window.pos(), size + extra)
    if not shown and not window.testAttribute(Qt.WidgetAttribute.WA_Moved) \
            and not too_large:
        return changed               # Qt places it; looked at again once shown
    x = min(max(frame.x(), area.left()), max(area.right() + 1 - frame.width(), area.left()))
    y = min(max(frame.y(), area.top()), max(area.bottom() + 1 - frame.height(), area.top()))
    if (x, y) != (frame.x(), frame.y()):
        parent = window.parentWidget()
        if recentre and parent is not None and isinstance(window, QDialog):
            middle = parent.window().frameGeometry().center()
            x = middle.x() - frame.width() // 2
            y = middle.y() - frame.height() // 2
            x = min(max(x, area.left()), max(area.right() + 1 - frame.width(), area.left()))
            y = min(max(y, area.top()), max(area.bottom() + 1 - frame.height(), area.top()))
        window.move(QPoint(x, y))
        changed = True
    return changed


class _Watcher(QObject):
    """Fits each dialog, pop-up and tool window as it is shown."""

    def eventFilter(self, watched, event):
        if event.type() == QEvent.Type.Show and not event.spontaneous() \
                and concerns(watched):
            try:
                fit(watched, recentre=True)
            except Exception:                           # noqa: BLE001
                pass             # a window that cannot be fitted still opens
            # Once it is on the screen its real frame and place are known.
            one = weakref.ref(watched)
            QTimer.singleShot(0, watched, lambda: one() and _again(one()))
        return False


def _again(window) -> None:
    try:
        if window.isVisible():
            fit(window, recentre=True)
    except Exception:                                   # noqa: BLE001
        pass


def install(application) -> QObject:
    """Watch every window *application* shows. Safe to call more than once."""
    watcher = getattr(application, '_foammeshFitScreenWatcher', None)
    if watcher is None:
        watcher = _Watcher(application)
        app_events.watch(application, watcher.eventFilter, QEvent.Type.Show)
        application._foammeshFitScreenWatcher = watcher
    return watcher
