"""FoamMesh's own title bar off Windows: a frameless window the system moves.

Qt's ``ExpandedClientAreaHint`` is not supported on Linux, so on X11, on
Wayland (and on macOS for now) the window is made frameless
(``Qt.FramelessWindowHint``) and the app asks the window system to do the
moving and resizing:

* moving is the title bar's: it calls ``QWindow.startSystemMove()`` on a
  caption drag (``set_native_caption(False)``);
* resizing is this module's: a band ``BAND`` px wide along the four edges and
  corners of the window shows the resize cursor, and a left press there calls
  ``QWindow.startSystemResize(edges)``. When the system refuses (the call
  returns False: an X11 window manager without ``_NET_WM_MOVERESIZE``, or
  macOS, which has no system resize in Qt), the drag is done by hand with
  ``setGeometry``, except on Wayland, where a client cannot place its window.

The window is full of child widgets up to its edges, several of them native
windows (the VTK view, the dock tree), so a mouse handler on the top-level
alone would never see a press at its edge. Every mouse event of the window
and of its native children passes through a ``QWindow`` first, so an
application event filter watches ``QWindow`` targets only and drops anything
that is not a mouse event or not inside this top-level. Positions are worked
out from each child window's position in its parent, never from the global
cursor position, which Wayland does not report.

Without a frame there is no border and, on Wayland and on X11 window managers
that shadow only decorated windows, no shadow either, so a 1 px border is
painted inside the window while it is neither maximised nor full screen.
"""
from __future__ import annotations

import logging

from PySide6.QtCore import QEvent, QObject, QPoint, QPointF, QRect, Qt
from PySide6.QtGui import QColor, QCursor, QGuiApplication, QPainter, QPalette, QWindow
from PySide6.QtWidgets import QApplication, QMenu

from foammesh.view.theming.host_tab import hosted_in_tab

logger = logging.getLogger(__name__)

try:                                                     # pragma: no cover - always present with PySide6
    from shiboken6 import Shiboken as _shiboken
except ImportError:                                      # pragma: no cover
    import shiboken6 as _shiboken

#: Width of the resize band along each edge, in device-independent pixels.
BAND = 6
#: How far a corner zone reaches along each edge from the corner.
CORNER = 2 * BAND
#: Width of the painted border while the window is not maximised.
BORDER = 1

_NO_EDGES = Qt.Edge(0)
_LEFT = Qt.Edge.LeftEdge
_RIGHT = Qt.Edge.RightEdge
_TOP = Qt.Edge.TopEdge
_BOTTOM = Qt.Edge.BottomEdge

_CURSORS = {
    _LEFT: Qt.CursorShape.SizeHorCursor,
    _RIGHT: Qt.CursorShape.SizeHorCursor,
    _TOP: Qt.CursorShape.SizeVerCursor,
    _BOTTOM: Qt.CursorShape.SizeVerCursor,
    _TOP | _LEFT: Qt.CursorShape.SizeFDiagCursor,
    _BOTTOM | _RIGHT: Qt.CursorShape.SizeFDiagCursor,
    _TOP | _RIGHT: Qt.CursorShape.SizeBDiagCursor,
    _BOTTOM | _LEFT: Qt.CursorShape.SizeBDiagCursor,
}

_MOVE = QEvent.Type.MouseMove
_PRESS = QEvent.Type.MouseButtonPress
_RELEASE = QEvent.Type.MouseButtonRelease
_LEAVE = QEvent.Type.Leave
_MOUSE_TYPES = frozenset({_MOVE, _PRESS, _RELEASE, _LEAVE})

_UNSIZED = (Qt.WindowState.WindowMaximized | Qt.WindowState.WindowFullScreen
            | Qt.WindowState.WindowMinimized)


def _pointer(obj) -> int:
    return _shiboken.getCppPointer(obj)[0]


def _is_wayland() -> bool:
    return (QGuiApplication.platformName() or '').lower().startswith('wayland')


def set_window_flags(window, flags) -> None:
    """``window.setWindowFlags(flags)`` keeping visibility, state and geometry.

    Qt hides a window whose flags change (its native window is recreated), so
    a shown window is put back where it was and shown again. Before the first
    show this is a plain ``setWindowFlags``.
    """
    if window.windowFlags() == flags:
        return
    visible = window.isVisible()
    state = window.windowState()
    geometry = window.normalGeometry() if state & _UNSIZED else window.geometry()
    window.setWindowFlags(flags)
    if not visible:
        return
    if geometry.isValid():
        window.setGeometry(geometry)
    window.setWindowState(state)
    window.show()


def edges_at(pos: QPoint, width: int, height: int, band: int = BAND,
             corner: int = CORNER):
    """The edges of a ``width`` x ``height`` window that ``pos`` (local to it)
    grabs: one edge, two adjacent edges (a corner), or none."""
    x, y = pos.x(), pos.y()
    if x < 0 or y < 0 or x >= width or y >= height:
        return _NO_EDGES
    near_left, near_right = x < band, x >= width - band
    near_top, near_bottom = y < band, y >= height - band
    if not (near_left or near_right or near_top or near_bottom):
        return _NO_EDGES
    # A corner reaches ``corner`` px along both edges, so it is easy to hit.
    in_left, in_right = x < corner, x >= width - corner
    in_top, in_bottom = y < corner, y >= height - corner
    vertical = _TOP if (near_top or ((near_left or near_right) and in_top)) else (
        _BOTTOM if (near_bottom or ((near_left or near_right) and in_bottom)) else _NO_EDGES)
    horizontal = _LEFT if (near_left or ((near_top or near_bottom) and in_left)) else (
        _RIGHT if (near_right or ((near_top or near_bottom) and in_right)) else _NO_EDGES)
    return vertical | horizontal


class _ApplicationFilter(QObject):
    """Watches mouse events of every ``QWindow`` in the application and hands
    the ones inside the chrome's top-level to it."""

    def __init__(self, chrome):
        super().__init__()
        self._chrome = chrome

    def eventFilter(self, watched, event):                # noqa: N802 - Qt API
        if not isinstance(watched, QWindow):
            return False
        if event.type() not in _MOUSE_TYPES:
            return False
        try:
            return self._chrome._mouse(watched, event)
        except Exception:                                 # noqa: BLE001
            logger.exception('Window edge handling failed')
            return False


class _WindowFilter(QObject):
    """Watches the top-level widget itself: paint (the border), state and
    native-window changes."""

    def __init__(self, chrome):
        super().__init__()
        self._chrome = chrome

    def eventFilter(self, watched, event):                # noqa: N802 - Qt API
        kind = event.type()
        chrome = self._chrome
        if not (chrome._filtering and _shiboken.isValid(chrome._window)):
            # The window is being destroyed (measured: ``~QWidget`` still
            # sends events after its Python wrapper is invalid).
            return False
        if kind == QEvent.Type.Paint:
            return self._chrome._paint(watched, event)
        if kind in (QEvent.Type.WindowStateChange, QEvent.Type.Show,
                    QEvent.Type.WinIdChange):
            self._chrome.sync()
        elif kind == QEvent.Type.Hide:
            self._chrome._clear_cursor()
        return False


class GenericChrome:
    """Frameless window, system move and resize, a themed 1 px border."""

    def __init__(self, window, title_bar) -> None:
        self._window = window
        self._bar = title_bar
        self._root = 0
        self._cursor_shape = None
        self._manual = None
        self._border_color: QColor | None = None
        self._border_on = False
        self._saved_margins = window.contentsMargins()
        self._saved_flags = window.windowFlags()
        if hasattr(title_bar, 'set_native_caption'):
            title_bar.set_native_caption(False)
        set_window_flags(window, window.windowFlags() | Qt.WindowType.FramelessWindowHint)
        self._window_filter = _WindowFilter(self)
        window.installEventFilter(self._window_filter)
        self._app_filter = _ApplicationFilter(self)
        QApplication.instance().installEventFilter(self._app_filter)
        # A deleted window must not leave the application filter behind.
        self._filtering = True
        app_filter = self._app_filter

        def drop(*_args, chrome=self):
            chrome._filtering = False
            app = QApplication.instance()
            # At exit Qt may have deleted the filter already (measured on
            # xcb, 2026-12-02: "Internal C++ object already deleted").
            if app is not None and _shiboken.isValid(app_filter):
                app.removeEventFilter(app_filter)
        window.destroyed.connect(drop)
        self.sync()

    # -- the contract ----------------------------------------------------
    def native_event(self, event_type, message):
        """Nothing to answer off Windows."""
        return None

    def show_system_menu(self, global_pos: QPoint) -> None:
        """A small window menu at ``global_pos``: X11 has no standard request
        for the window manager's own menu and Qt exposes none on Wayland."""
        menu = self.system_menu()
        menu.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        menu.popup(global_pos)

    def sync(self) -> None:
        """Follow the window's state: the border, the margins it needs and
        the native window the edge filter compares against."""
        window = self._window
        if not _shiboken.isValid(window):
            return
        handle = window.windowHandle()
        self._root = _pointer(handle) if handle is not None else 0
        border = not (window.windowState() & _UNSIZED)
        if border != self._border_on:
            self._border_on = border
            margin = BORDER if border else 0
            base = self._saved_margins
            window.setContentsMargins(base.left() + margin, base.top() + margin,
                                      base.right() + margin, base.bottom() + margin)
        if not border:
            self._clear_cursor()
        window.update()

    def remove(self) -> None:
        """Back to the native title bar and frame."""
        app = QApplication.instance()
        if app is not None and _shiboken.isValid(self._app_filter):
            app.removeEventFilter(self._app_filter)
        self._filtering = False
        self._window.removeEventFilter(self._window_filter)
        self._clear_cursor()
        self._manual = None
        self._border_on = False
        self._window.setContentsMargins(self._saved_margins)
        # The flags saved at install come back, with any hint set since then.
        # Plain integers, because ``~`` on PySide's ``Qt.WindowType`` drops
        # bits it has no member for (measured: the close-button hint).
        frameless = Qt.WindowType.FramelessWindowHint.value
        value = self._saved_flags.value | (self._window.windowFlags().value & ~frameless)
        if not self._saved_flags.value & frameless:
            value &= ~frameless
        flags = Qt.WindowType(value)
        set_window_flags(self._window, flags)
        self._window.update()

    # -- additions ---------------------------------------------------------
    def set_border_color(self, color) -> None:
        """The border colour (a theme token value); ``None`` follows the
        window palette's ``Mid`` role."""
        self._border_color = QColor(color) if color is not None else None
        self._window.update()

    def border_visible(self) -> bool:
        return self._border_on

    def edges_at(self, local: QPoint):
        """The resize edges at ``local`` (window coordinates), none while the
        window cannot be resized by its edges."""
        if not self._resizable():
            return _NO_EDGES
        return edges_at(local, self._window.width(), self._window.height())

    def system_menu(self) -> QMenu:
        """The window menu ``show_system_menu`` shows, built afresh."""
        window = self._window
        state = window.windowState()
        menu = QMenu(window)
        restore = menu.addAction('Restore')
        restore.setEnabled(bool(state & (Qt.WindowState.WindowMaximized
                                         | Qt.WindowState.WindowFullScreen)))
        restore.triggered.connect(lambda: self._bar.trigger('maximize'))
        minimise = menu.addAction('Minimise')
        minimise.triggered.connect(lambda: self._bar.trigger('minimize'))
        # Erevnaa tab handover (2026-12-19): no minimise while hosted by
        # Erevnaa.AI in a tab.
        minimise.setVisible(not hosted_in_tab())
        maximise = menu.addAction('Maximise')
        maximise.setEnabled(not restore.isEnabled())
        maximise.triggered.connect(lambda: self._bar.trigger('maximize'))
        menu.addSeparator()
        close = menu.addAction('Close')
        close.setShortcut('Alt+F4')
        close.triggered.connect(lambda: self._bar.trigger('close'))
        return menu

    # -- internals ---------------------------------------------------------
    def _resizable(self) -> bool:
        window = self._window
        if window.windowState() & _UNSIZED:
            return False
        return window.minimumSize() != window.maximumSize()

    def _local(self, target: QWindow, point: QPointF) -> QPoint | None:
        """``point`` in ``target`` as a point in the top-level, or ``None``
        when ``target`` is not inside it. Only window positions relative to
        their parents are used, which Wayland reports truthfully."""
        root = self._root
        if not root:
            return None
        x, y = point.x(), point.y()
        window = target
        while True:
            if _pointer(window) == root:
                return QPoint(int(x), int(y))
            parent = window.parent()
            if parent is None:
                return None
            position = window.position()
            x += position.x()
            y += position.y()
            window = parent

    def _mouse(self, target: QWindow, event) -> bool:
        kind = event.type()
        if self._manual is not None:
            return self._manual_drag(kind, event)
        if kind == _LEAVE:
            if self._root and _pointer(target) == self._root:
                self._clear_cursor()
            return False
        local = self._local(target, event.position())
        if local is None:
            return False
        edges = self.edges_at(local)
        if kind == _MOVE:
            if event.buttons() == Qt.MouseButton.NoButton:
                self._show_cursor(edges)
            return False
        if kind == _PRESS and edges and event.button() == Qt.MouseButton.LeftButton:
            self._start_resize(edges, event)
            return True
        return False

    def _start_resize(self, edges, event) -> None:
        handle = self._window.windowHandle()
        if handle is not None and handle.startSystemResize(edges):
            return
        if _is_wayland():
            return
        self._manual = (edges, event.globalPosition().toPoint(), self._window.geometry())

    def _manual_drag(self, kind, event) -> bool:
        if kind == _RELEASE:
            self._manual = None
            return True
        if kind != _MOVE:
            return kind == _PRESS
        edges, start, geometry = self._manual
        delta = event.globalPosition().toPoint() - start
        rect = QRect(geometry)
        window = self._window
        minimum, maximum = window.minimumSize(), window.maximumSize()
        if edges & _LEFT:
            left = min(rect.left() + delta.x(), rect.right() - minimum.width() + 1)
            rect.setLeft(max(left, rect.right() - maximum.width() + 1))
        if edges & _RIGHT:
            rect.setRight(rect.right() + delta.x())
        if edges & _TOP:
            top = min(rect.top() + delta.y(), rect.bottom() - minimum.height() + 1)
            rect.setTop(max(top, rect.bottom() - maximum.height() + 1))
        if edges & _BOTTOM:
            rect.setBottom(rect.bottom() + delta.y())
        window.setGeometry(rect)
        return True

    def _show_cursor(self, edges) -> None:
        shape = _CURSORS.get(edges) if edges else None
        if shape is None:
            self._clear_cursor()
            return
        if shape == self._cursor_shape:
            return
        # An override cursor, because the pointer may be over a native child
        # window whose own cursor a top-level cursor would not change.
        if self._cursor_shape is None:
            QGuiApplication.setOverrideCursor(QCursor(shape))
        else:
            QGuiApplication.changeOverrideCursor(QCursor(shape))
        self._cursor_shape = shape

    def _clear_cursor(self) -> None:
        if self._cursor_shape is None:
            return
        self._cursor_shape = None
        QGuiApplication.restoreOverrideCursor()

    def _paint(self, window, event) -> bool:
        if not self._border_on:
            return False
        type(window).paintEvent(window, event)
        color = self._border_color or window.palette().color(QPalette.ColorRole.Mid)
        painter = QPainter(window)
        try:
            painter.setPen(color)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRect(window.rect().adjusted(0, 0, -1, -1))
        finally:
            painter.end()
        return True
