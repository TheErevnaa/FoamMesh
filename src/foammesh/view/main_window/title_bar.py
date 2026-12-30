"""FoamMesh's own title bar: one 32 px row in place of the native caption.

User decision 2026-12-02. On Windows, Linux X11 and Linux Wayland the window
draws its own title bar, and the separate 24 px menu row goes into it. Left to
right the row holds:

* the application icon (16 px; a click opens the system menu, a double-click
  closes the window, as on Windows);
* the window's existing menu bar (File, Edit, Mesh, View, Settings, Help) at
  its full width, so Qt never folds it into its "..." extension button;
* the window title (the open case's name), at its full width;
* free space to drag the window by, then the mesher and cores controls
  (:meth:`TitleBar.setControls`) and, right beside them, the CPU and RAM meters
  (:meth:`TitleBar.setMeters`). In a narrow window the meters lose their bars,
  then the controls shorten, and the name is elided last (Plan 57; :func:`fit`);
* minimise, maximise/restore and close, 46 x 32 px each as on Windows 11
  (maximise/restore alone while hosted by Erevnaa.AI in a tab; Erevnaa tab
  handover, 2026-12-19, :mod:`foammesh.view.theming.host_tab`).

The bar does not decide how the platform frame works; the window frame code
does. It answers two questions for that code -- what is under a point
(:meth:`TitleBar.region_at`) and where each button is
(:meth:`TitleBar.button_rect`) -- and takes two orders from it:

* :meth:`TitleBar.set_native_caption` -- on, the platform moves the window
  (Windows answers ``HTCAPTION``) and the bar starts no move and ignores
  double-clicks on the caption; off (the default, what Linux uses), a drag on
  the caption calls ``QWindow.startSystemMove`` and a double-click toggles
  maximise. When the platform refuses the system move (an X11 window manager
  without ``_NET_WM_MOVERESIZE``) and it is not Wayland, the bar moves the
  window itself for the rest of the drag.
* :meth:`TitleBar.set_native_button_state` -- the platform owns the mouse over
  a button (Windows answers ``HTMAXBUTTON`` so Windows 11 shows its snap
  layouts, and Qt then gets no mouse events there); the bar only draws the
  hover or pressed state it is told.

The button glyphs are drawn with QPainter in device pixels: 1 px lines on a
10 px glyph at device-pixel ratio 1, scaled and snapped to whole device pixels
at any other ratio. Their colours are Qt properties the style sheet sets
(``titlebar.qss.tmpl``) from the theme tokens, so light and dark both follow
the theme; the defaults below are only for a widget shown with no theme.
"""
from __future__ import annotations

from PySide6.QtCore import (
    Property, QCoreApplication, QEvent, QObject, QPoint, QPointF, QRect, QRectF, QSize, Qt,
    QTimer, Signal)
from PySide6.QtGui import (
    QColor, QFontMetrics, QGuiApplication, QPainter, QPen, QResizeEvent)
from PySide6.QtWidgets import (
    QAbstractButton, QApplication, QHBoxLayout, QMainWindow, QMenuBar, QSizePolicy,
    QWidget)

from foammesh.support.weak_slot import weak_slot
from foammesh.view.theming.host_tab import hosted_in_tab
from foammesh.view.theming.metrics import GAP_SECTION

#: The order of the window buttons, left to right.
BUTTONS = ('minimize', 'maximize', 'close')
#: The buttons not drawn while hosted by Erevnaa.AI in a tab (Erevnaa tab
#: handover, 2026-12-19).
HOSTED_HIDDEN = ('minimize', 'close')
#: The states a button is drawn in.
STATES = ('normal', 'hover', 'pressed')

#: Windows 11 caption buttons are 46 x 32 logical px.
BUTTON_WIDTH = 46
#: The glyph is a 10 px square at device-pixel ratio 1.
GLYPH_SIZE = 10
#: The icon cell: 16 px icon with 8 px either side, so it sits square in the row.
ICON_SIZE = 16
ICON_CELL_WIDTH = 32
#: The gap between a trailing control row and the window buttons.
TRAILING_GAP = 8



#: While the name is cut shorter than this, the meters give way to it.
NAME_MINIMUM = 56


def fit(room: int, name: int, controls, meters) -> None:
    """Shorten *controls* and *meters* until the *name* has its whole width in
    *room*: the meters' bars go first, then the controls shorten. What is
    still missing after that the name gives, down to :data:`NAME_MINIMUM`;
    below that there is no room for the meters. Either may be None."""
    def taken(meter, control):
        return ((controls.widthAt(control) if controls is not None else 0)
                + (meters.widthAt(meter) if meters is not None else 0))
    last = controls.LEVELS[-1] if controls is not None else 0
    steps = [(0, 0)] + [(1, control) for control in range(last + 1)]
    chosen = next((step for step in steps if name + taken(*step) <= room), None)
    if chosen is None:
        least = min(name, NAME_MINIMUM)
        chosen = (1, last) if least + taken(1, last) <= room else (2, last)
    if controls is not None:
        controls.setLevel(chosen[1])
    if meters is not None:
        meters.setLevel(chosen[0])


class MenuRowCorner(QWidget):
    """The controls and the meters at the right end of the menu row, under the
    window system's own title bar, which shows the case's name itself."""

    def __init__(self, window: QMainWindow, controls: QWidget | None,
                 meters: QWidget | None):
        super().__init__(window)
        self.setObjectName('menuRowCorner')
        self._window = window
        self._controls = controls
        self._meters = meters
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(GAP_SECTION)
        for widget in (controls, meters):
            if widget is not None:
                hidden = widget.isHidden()
                layout.addWidget(widget)
                widget.setHidden(hidden)
        window.installEventFilter(self)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if watched is self._window and event.type() == QEvent.Type.Resize:
            self.arrange()
        return False

    def event(self, event) -> bool:
        done = super().event(event)
        if event.type() == QEvent.Type.LayoutRequest:
            self.arrange()
            menubar = self._window.menuBar()
            if self.width() != self.sizeHint().width():
                # DP-9563. The menu row gives its corner a width when it is
                # resized itself, from the texts before arrange() chose
                # longer ones, and gave the longer ones no room.
                QCoreApplication.sendEvent(
                    menubar, QResizeEvent(menubar.size(), menubar.size()))
        return done

    def arrange(self) -> None:
        menubar = self._window.menuBar()
        titles = [menubar.actionGeometry(action).right()
                  for action in menubar.actions() if action.isVisible()]
        fit(self._window.width() - max(titles, default=0)
            - 2 * GAP_SECTION, 0,
            *(widget if widget is not None and not widget.isHidden() else None
              for widget in (self._controls, self._meters)))


class _ElidedTitle(QWidget):
    """The window title, elided to fit, drawn in the widget's own font and
    foreground colour. It is never wider than its text, and as it asks for no
    width of its own it never widens the window."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._text = ''
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

    def text(self) -> str:
        return self._text

    def setText(self, text: str) -> None:
        if text != self._text:
            self._text = text
            self.setAccessibleName(text)
            self.setMaximumWidth(self.fullWidth())
            self.update()

    def fullWidth(self) -> int:
        """What the whole text needs."""
        if not self._text:
            return 0
        return QFontMetrics(self.font()).horizontalAdvance(self._text) + 2

    def changeEvent(self, event) -> None:
        super().changeEvent(event)
        if event.type() in (QEvent.Type.FontChange, QEvent.Type.StyleChange):
            self.setMaximumWidth(self.fullWidth())

    def elidedText(self) -> str:
        """The text as it is drawn at the current width."""
        return QFontMetrics(self.font()).elidedText(
            self._text, Qt.TextElideMode.ElideMiddle, max(0, self.width()))

    def sizeHint(self) -> QSize:
        return QSize(0, QFontMetrics(self.font()).height())

    def minimumSizeHint(self) -> QSize:
        return QSize(0, 0)

    def paintEvent(self, event) -> None:
        with QPainter(self) as painter:
            painter.setPen(self.palette().color(self.foregroundRole()))
            painter.setFont(self.font())
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                             self.elidedText())


class _Icon(QWidget):
    """The window icon at 16 px, centred in a 32 x 32 cell."""

    def __init__(self, window: QWidget, parent: QWidget | None = None):
        super().__init__(parent)
        self._window = window
        self.setFixedSize(ICON_CELL_WIDTH, TitleBar.HEIGHT)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

    def paintEvent(self, event) -> None:
        icon = self._window.windowIcon()
        if icon.isNull():
            icon = QApplication.windowIcon()
        if icon.isNull():
            return
        ratio = self.devicePixelRatioF()
        pixmap = icon.pixmap(QSize(ICON_SIZE, ICON_SIZE), ratio)
        target = QRect(0, 0, ICON_SIZE, ICON_SIZE)
        target.moveCenter(self.rect().center())
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
            painter.drawPixmap(target, pixmap)


class _WindowButton(QAbstractButton):
    """One caption button. Its state is held here, not read from the mouse,
    because over a native button (Windows snap layouts) Qt sees no mouse at
    all and the window frame code tells the bar what to draw."""

    def __init__(self, kind: str, parent: QWidget | None = None):
        super().__init__(parent)
        self.kind = kind
        self._state = 'normal'
        self._restore = False
        close = kind == 'close'
        self._glyph = QColor('#1b1f27')
        self._glyphActive = QColor('#ffffff') if close else QColor('#0f1114')
        self._hoverBackground = QColor('#c42b1c') if close else QColor('#d5d9e0')
        self._pressedBackground = QColor('#b3271a') if close else QColor('#c4c9d1')
        self.setFixedSize(BUTTON_WIDTH, TitleBar.HEIGHT)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setCursor(Qt.CursorShape.ArrowCursor)

    # -- colours the style sheet sets (qproperty-...) ------------------------ #

    def _get_glyph(self) -> QColor:
        return self._glyph

    def _set_glyph(self, colour: QColor) -> None:
        self._glyph = QColor(colour)
        self.update()

    def _get_glyph_active(self) -> QColor:
        return self._glyphActive

    def _set_glyph_active(self, colour: QColor) -> None:
        self._glyphActive = QColor(colour)
        self.update()

    def _get_hover(self) -> QColor:
        return self._hoverBackground

    def _set_hover(self, colour: QColor) -> None:
        self._hoverBackground = QColor(colour)
        self.update()

    def _get_pressed(self) -> QColor:
        return self._pressedBackground

    def _set_pressed(self, colour: QColor) -> None:
        self._pressedBackground = QColor(colour)
        self.update()

    glyphColor = Property(QColor, _get_glyph, _set_glyph)
    glyphActiveColor = Property(QColor, _get_glyph_active, _set_glyph_active)
    hoverBackground = Property(QColor, _get_hover, _set_hover)
    pressedBackground = Property(QColor, _get_pressed, _set_pressed)

    # -- state ----------------------------------------------------------------- #

    def state(self) -> str:
        return self._state

    def setState(self, state: str) -> None:
        if state not in STATES:
            raise ValueError(f'unknown button state: {state!r}')
        if state != self._state:
            self._state = state
            self.update()

    def setRestore(self, restore: bool) -> None:
        """The maximise button draws the restore glyph while the window is
        maximised."""
        if restore != self._restore:
            self._restore = restore
            self.update()

    def isRestore(self) -> bool:
        return self._restore

    def background(self) -> QColor | None:
        """The fill drawn behind the glyph in the current state, or None."""
        if self._state == 'hover':
            return self._hoverBackground
        if self._state == 'pressed':
            return self._pressedBackground
        return None

    def glyph(self) -> QColor:
        """The glyph colour in the current state."""
        return self._glyph if self._state == 'normal' else self._glyphActive

    def enterEvent(self, event) -> None:
        self.setState('pressed' if self.isDown() else 'hover')
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:
        self.setState('normal')
        super().leaveEvent(event)

    def mousePressEvent(self, event) -> None:
        super().mousePressEvent(event)
        if event.button() == Qt.MouseButton.LeftButton:
            self.setState('pressed')

    def mouseReleaseEvent(self, event) -> None:
        inside = self.rect().contains(event.position().toPoint())
        self.setState('hover' if inside else 'normal')
        super().mouseReleaseEvent(event)

    def sizeHint(self) -> QSize:
        return QSize(BUTTON_WIDTH, TitleBar.HEIGHT)

    # -- drawing ---------------------------------------------------------------- #

    def paintEvent(self, event) -> None:
        with QPainter(self) as painter:
            background = self.background()
            if background is not None:
                painter.fillRect(self.rect(), background)
            ratio = self.devicePixelRatioF() or 1.0
            # Draw in device pixels so every line lands on whole pixels.
            painter.scale(1.0 / ratio, 1.0 / ratio)
            line = max(1, round(ratio))
            size = round(GLYPH_SIZE * ratio)
            size += (size - line) % 2  # same parity as the line, so it centres
            width = round(self.width() * ratio)
            height = round(self.height() * ratio)
            left = (width - size) // 2
            top = (height - size) // 2
            pen = QPen(self.glyph())
            pen.setWidth(line)
            pen.setCapStyle(Qt.PenCapStyle.FlatCap)
            pen.setJoinStyle(Qt.PenJoinStyle.MiterJoin)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            half = line / 2.0
            if self.kind == 'minimize':
                y = top + size // 2
                painter.fillRect(QRect(left, y - line // 2, size, line), self.glyph())
            elif self.kind == 'maximize' and not self._restore:
                painter.drawRect(QRectF(left + half, top + half, size - line, size - line))
            elif self.kind == 'maximize':
                offset = max(2 * line, round(2 * ratio))
                front = size - offset
                painter.drawRect(QRectF(left + half, top + offset + half,
                                        front - line, front - line))
                # The window behind: its top and right edges only.
                right = left + size - half
                painter.drawLine(QPointF(left + offset + half, top + half),
                                 QPointF(right, top + half))
                painter.drawLine(QPointF(right, top + half),
                                 QPointF(right, top + front - half))
            else:
                painter.setRenderHint(QPainter.RenderHint.Antialiasing)
                pen.setCapStyle(Qt.PenCapStyle.SquareCap)
                painter.setPen(pen)
                a, b = left + half, left + size - half
                c, d = top + half, top + size - half
                painter.drawLine(QPointF(a, c), QPointF(b, d))
                painter.drawLine(QPointF(b, c), QPointF(a, d))


class TitleBar(QWidget):
    """The window's 32 px title row: icon, menus, title, window buttons."""

    HEIGHT = 32
    #: A right-click on the caption, or a click on the icon, asks for the
    #: system menu; the argument is the global position to open it at.
    systemMenuRequested = Signal(QPoint)

    def __init__(self, window: QMainWindow, menubar: QMenuBar, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName('titleBar')
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        self.setFixedHeight(self.HEIGHT)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self._window = window
        self._native_caption = False
        #: Global position of a left press on the caption, until it becomes
        #: a move or is released.
        self._press_pos: QPoint | None = None
        #: (press position, window position) while the bar moves the window
        #: itself because the platform refused a system move.
        self._manual_move: tuple[QPoint, QPoint] | None = None

        self.menubar = menubar
        menubar.setNativeMenuBar(False)
        if menubar.maximumHeight() != menubar.minimumHeight():
            menubar.setFixedHeight(24)

        self._icon = _Icon(window, self)
        self._icon.setObjectName('titleBarIcon')
        self._title = _ElidedTitle(self)
        self._title.setObjectName('titleBarTitle')
        self._buttons: dict[str, _WindowButton] = {}
        names = {'minimize': 'titleBarMinimise', 'maximize': 'titleBarMaximise',
                 'close': 'titleBarClose'}
        for kind in BUTTONS:
            button = _WindowButton(kind, self)
            button.setObjectName(names[kind])
            button.clicked.connect(lambda _checked=False, k=kind: self.trigger(k))
            self._buttons[kind] = button
        #: Erevnaa tab handover (2026-12-19): hosted by Erevnaa.AI in a tab,
        #: the bar shows maximise/restore only. The tab has its own close,
        #: and minimise means nothing inside a tab, so neither is drawn and
        #: a minimise asked of the bar (system menu) does nothing.
        self._hosted = hosted_in_tab()

        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self._icon)
        layout.addWidget(menubar, 0, Qt.AlignmentFlag.AlignVCenter)
        layout.addSpacing(GAP_SECTION)
        # The name has first claim on the width up to its own; the stretch
        # after it is the free space.
        layout.addWidget(self._title, 1000)
        layout.addStretch(1)
        layout.addSpacing(GAP_SECTION)
        layout.addSpacing(TRAILING_GAP)
        self._controls: QWidget | None = None
        self._meters: QWidget | None = None
        for kind in BUTTONS:
            layout.addWidget(self._buttons[kind])
            if self._hosted and kind in HOSTED_HIDDEN:
                self._buttons[kind].setHidden(True)

        self._fit_menubar()
        menubar.installEventFilter(self)
        window.installEventFilter(self)
        window.windowTitleChanged.connect(self.set_title)
        window.windowIconChanged.connect(lambda _icon: self._icon.update())
        self.set_title(window.windowTitle())
        self._retranslate()

    # -- the contract ------------------------------------------------------------ #

    def region_at(self, global_pos: QPoint) -> str:
        """What is under ``global_pos``: 'outside', 'caption', 'icon',
        'client' (a child that takes the press itself, such as a menu title)
        or one of 'minimize', 'maximize', 'close'."""
        local = self.mapFromGlobal(global_pos)
        if not self.isVisible() or not self.rect().contains(local):
            return 'outside'
        for kind, button in self._buttons.items():
            if button.isVisible() and button.geometry().contains(local):
                return kind
        if self._icon.isVisible() and self._icon.geometry().contains(local):
            return 'icon'
        menubar = self.menubar
        if menubar.isVisible() and menubar.geometry().contains(local):
            action = menubar.actionAt(menubar.mapFrom(self, local))
            return 'client' if action is not None else 'caption'
        known = {self._icon, self._title, menubar, *self._buttons.values()}
        for child in self.children():
            if (isinstance(child, QWidget) and child not in known and child.isVisible()
                    and child.geometry().contains(local)):
                return 'client'
        return 'caption'

    def button_rect(self, button: str) -> QRect:
        """The button's rectangle in global (logical) coordinates."""
        widget = self._button(button)
        return QRect(widget.mapToGlobal(QPoint(0, 0)), widget.size())

    def set_native_button_state(self, button: str | None, state: str) -> None:
        """Draw ``button`` in ``state`` ('normal', 'hover' or 'pressed') and
        every other button as normal; ``button`` None clears all three."""
        if state not in STATES:
            raise ValueError(f'unknown button state: {state!r}')
        if button is not None:
            self._button(button)
        for kind, widget in self._buttons.items():
            widget.setState(state if kind == button else 'normal')

    def trigger(self, button: str) -> None:
        """Do what the button does: minimise, maximise or restore, close."""
        self._button(button)
        window = self._window
        if button == 'minimize':
            if not self._hosted:
                window.showMinimized()
        elif button == 'maximize':
            self.toggle_maximized()
        else:
            window.close()
        # The pointer may never leave the button that was used (the window
        # moved or went away under it), so nothing keeps it lit.
        self.set_native_button_state(None, 'normal')

    def set_native_caption(self, on: bool) -> None:
        """On: the platform moves the window from the caption, so the bar
        starts no move and leaves double-clicks to the platform."""
        self._native_caption = bool(on)
        self._press_pos = None
        self._manual_move = None

    def native_caption(self) -> bool:
        return self._native_caption

    def set_app_name(self, name: str) -> None:
        """The application's name, which the row leaves out of its title.

        User decision 2026-12-02: the icon already says which application
        this is, so the row shows only what follows the name in the window
        title (the case name and its unsaved mark) and nothing when no case
        is open. The window's own title, which the taskbar shows, keeps it.
        """
        self._app_name = str(name or '')
        self.set_title(self._window.windowTitle())

    def set_title(self, text: str) -> None:
        text = str(text or '')
        name = getattr(self, '_app_name', '')
        if name and text.startswith(name):
            text = text[len(name):].lstrip(' —–-').strip()
        self._title.setText(text)
        self.setToolTip(text)
        self._arrange()

    # -- helpers the window frame code and the tests read ------------------- #

    def title(self) -> str:
        return self._title.text()

    def hosted(self) -> bool:
        """True when the bar was built hosted by Erevnaa.AI in a tab."""
        return self._hosted

    def shown_buttons(self) -> tuple[str, ...]:
        """The window buttons the bar draws, left to right."""
        buttons = getattr(self, '_buttons', {})
        return tuple(kind for kind in BUTTONS
                     if kind in buttons and not buttons[kind].isHidden())

    def elided_title(self) -> str:
        return self._title.elidedText()

    def button(self, button: str) -> QAbstractButton:
        return self._button(button)

    def button_state(self, button: str) -> str:
        return self._button(button).state()

    def toggle_maximized(self) -> None:
        if self._window.isMaximized():
            self._window.showNormal()
        else:
            self._window.showMaximized()

    def _button(self, button: str) -> _WindowButton:
        try:
            return self._buttons[button]
        except KeyError:
            raise ValueError(f'unknown window button: {button!r}') from None

    def _start_system_move(self) -> bool:
        """The seam the caption drag goes through: ask the platform to move
        the window. False when there is no native window or the platform
        refuses."""
        handle = self._window.windowHandle()
        return bool(handle is not None and handle.startSystemMove())

    def setControls(self, widget: QWidget) -> None:
        """The mesher and cores controls, just left of the meters (user,
        2026-12-11). *widget* has ``LEVELS``, ``widthAt`` and ``setLevel``."""
        self._place(widget, self.layout().indexOf(self._title) + 2)
        self._controls = widget
        self._arrange()

    def setMeters(self, widget: QWidget) -> None:
        """The CPU and RAM meters, just left of the window buttons. *widget*
        has ``widthAt`` and ``setLevel``."""
        self._place(widget, self.layout().count() - len(BUTTONS) - 1)
        self._meters = widget
        self._arrange()

    def _place(self, widget: QWidget, index: int) -> None:
        """Put *widget* in the row, shown or hidden as it was. It is a child
        of the bar, so :meth:`region_at` reads it as 'client' and a press on
        it never moves the window."""
        layout = self.layout()
        if layout.indexOf(widget) >= 0:
            return
        hidden = widget.isHidden()
        widget.setParent(self)
        layout.insertWidget(index, widget, 0, Qt.AlignmentFlag.AlignVCenter)
        widget.setHidden(hidden)

    def trailing(self) -> list[QWidget]:
        """The controls and the meters placed, left to right."""
        return [widget for widget in (self._controls, self._meters)
                if widget is not None and widget.parent() is self]

    def _arrange(self) -> None:
        """Share the width out between the name, the controls and the meters
        (:func:`fit`)."""
        shown = [widget if widget is not None and not widget.isHidden()
                 and widget.parent() is self else None
                 for widget in (getattr(self, '_controls', None),
                                getattr(self, '_meters', None))]
        room = (self.width() - ICON_CELL_WIDTH - self.menubar.width()
                - 2 * GAP_SECTION - TRAILING_GAP
                - len(self.shown_buttons()) * BUTTON_WIDTH)
        fit(room, self._title.fullWidth(), *shown)

    def _fit_menubar(self) -> None:
        """The menu bar is exactly as wide as its titles, so Qt never puts
        them behind its "..." extension button; the title gives way instead."""
        menubar = self.menubar
        menubar.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        menubar.setFixedWidth(menubar.sizeHint().width())
        self._arrange()

    def _follow_window_state(self, force: bool = False) -> None:
        button = self._buttons['maximize']
        maximised = bool(self._window.windowState() & Qt.WindowState.WindowMaximized)
        if maximised == button.isRestore() and button.toolTip() and not force:
            return
        button.setRestore(maximised)
        name = self.tr('Restore') if maximised else self.tr('Maximise')
        button.setToolTip(name)
        button.setAccessibleName(name)

    def _retranslate(self) -> None:
        for kind, text in (('minimize', self.tr('Minimise')), ('close', self.tr('Close'))):
            self._buttons[kind].setToolTip(text)
            self._buttons[kind].setAccessibleName(text)
        self._follow_window_state(force=True)

    # -- events ------------------------------------------------------------------ #

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        kind = event.type()
        if watched is self._window:
            # A resize of a maximised window drops the maximised state with
            # no WindowStateChange (measured on PySide6 6.11), so the glyph
            # is checked on resizes too.
            if kind in (QEvent.Type.WindowStateChange, QEvent.Type.Resize,
                        QEvent.Type.Show):
                self._follow_window_state()
        elif watched is self.menubar and kind in (
                QEvent.Type.ActionAdded, QEvent.Type.ActionRemoved,
                QEvent.Type.ActionChanged, QEvent.Type.FontChange,
                QEvent.Type.StyleChange, QEvent.Type.LanguageChange,
                QEvent.Type.Polish):
            # Queued: the menu bar recomputes its own hint after the event.
            QTimer.singleShot(0, self, weak_slot(self._fit_menubar))
        return False

    def changeEvent(self, event) -> None:
        if event.type() == QEvent.Type.LanguageChange:
            self._retranslate()
        super().changeEvent(event)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._arrange()

    def event(self, event) -> bool:
        done = super().event(event)
        # A control was shown, hidden or asks for another width.
        if event.type() == QEvent.Type.LayoutRequest:
            self._arrange()
        return done

    def showEvent(self, event) -> None:
        self._retranslate()
        self._fit_menubar()
        super().showEvent(event)

    def mousePressEvent(self, event) -> None:
        region = self.region_at(event.globalPosition().toPoint())
        button = event.button()
        if region == 'icon' and button == Qt.MouseButton.LeftButton:
            corner = self._icon.mapToGlobal(QPoint(0, self._icon.height()))
            self.systemMenuRequested.emit(corner)
            event.accept()
            return
        if region == 'caption' and button == Qt.MouseButton.RightButton:
            self.systemMenuRequested.emit(event.globalPosition().toPoint())
            event.accept()
            return
        if (region == 'caption' and button == Qt.MouseButton.LeftButton
                and not self._native_caption):
            self._press_pos = event.globalPosition().toPoint()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        here = event.globalPosition().toPoint()
        held = bool(event.buttons() & Qt.MouseButton.LeftButton)
        if self._manual_move is not None and held:
            press, origin = self._manual_move
            self._window.move(origin + (here - press))
            event.accept()
            return
        if self._press_pos is not None and not self._native_caption and held:
            if (here - self._press_pos).manhattanLength() >= QApplication.startDragDistance():
                press, self._press_pos = self._press_pos, None
                if not self._start_system_move() and not self._platform_is_wayland():
                    # An X11 window manager without _NET_WM_MOVERESIZE
                    # refuses the system move; the bar then moves the window
                    # itself until the button is released. Wayland allows
                    # no client-side move, so there it stays put.
                    self._manual_move = (press, self._window.pos())
                    self._window.move(self._window.pos() + (here - press))
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        self._press_pos = None
        self._manual_move = None
        super().mouseReleaseEvent(event)

    @staticmethod
    def _platform_is_wayland() -> bool:
        """The seam the hand-move fallback reads: is the Qt platform plugin
        Wayland (where a client cannot place its own window)?"""
        return QGuiApplication.platformName().lower().startswith('wayland')

    def mouseDoubleClickEvent(self, event) -> None:
        if event.button() != Qt.MouseButton.LeftButton:
            super().mouseDoubleClickEvent(event)
            return
        region = self.region_at(event.globalPosition().toPoint())
        if region == 'icon':
            event.accept()
            self._window.close()
            return
        if region == 'caption' and not self._native_caption:
            event.accept()
            self._press_pos = None
            self._manual_move = None
            self.toggle_maximized()
            return
        super().mouseDoubleClickEvent(event)
