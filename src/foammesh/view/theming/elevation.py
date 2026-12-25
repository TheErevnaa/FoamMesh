"""Plan 44 MF1: elevation (the mockup's box-shadow) without a graphics effect.

``QGraphicsDropShadowEffect`` renders its whole subtree offscreen, blurs the
text, blanks over a GL window and cannot sit on a top-level popup. So nothing
here ever installs a ``QGraphicsEffect`` on a content tree. Instead:

* **Top-level popups** (menus, popovers, the snapshot, the scale popover) are
  made frameless and translucent, and a pre-blurred 9-slice shadow ring is
  painted into a transparent margin that the window manager composites.
* **Child surfaces** (sheet, console card, minimised pill) get a sibling
  overlay behind them that paints the same ring into the host's margin.
* When a runtime probe says translucency cannot be trusted (software GL,
  remote desktop, a GL host that cannot blend, ``FOAMMESH_FLAT_ELEVATION``),
  nothing is drawn: mode ``'none'``. DP-6587 (user decision 2026-12-02: "Let's
  not have this edge. The shadow is not necessary."). The Plan 43 section 11
  stand-in that used to be drawn there -- a 1 px ``border.default`` outer line
  and a 1 px light inner highlight, painted anti-aliased by a click-through
  child -- read as a thin shadow-like edge behind the native sheet, pill and
  panels, inside their 1-bit masks.

Token names (MF0): ``shadow.menu|sheet|low|card|popover|snap``,
``border.default`` and the ``overlay.*`` grounds. They are read with fallbacks
so this module works before MF0 lands.
"""
from __future__ import annotations

import math
import os
import sys
import weakref

from PySide6.QtCore import QEvent, QObject, QRectF, Qt
from PySide6.QtGui import QColor, QGuiApplication, QImage, QPainter, QPixmap
from PySide6.QtWidgets import QWidget

#: name -> (dx, dy, blur, shadow token, fallback shadow colour, radius metric, fallback radius)
#: DP-6588 (user decision 2026-12-02): a level whose radius is the corner of
#: a panel floating over the 3D view (sheet, card, chip, popover, snap) has
#: no metric of its own (``None``): its ring follows the one panel corner,
#: ``smooth_corners.RADIUS``. The sheet's 7 and the popover's 5 are gone.
#: ``menu`` keeps ``RADIUS_MENU``: menus are top-level popups of the window,
#: not panels over the view.
LEVELS = {
    'menu': (0, 10, 30, 'shadow.menu', '#000000cc', 'RADIUS_MENU', 5),
    'sheet': (0, 12, 40, 'shadow.sheet', '#000000bb', None, 6),
    'card': (0, -8, 24, 'shadow.low', '#00000066', None, 6),
    'chip': (0, 6, 20, 'shadow.popover', '#00000088', None, 6),
    'popover': (0, 8, 24, 'shadow.popover', '#00000088', None, 6),
    'snap': (0, 12, 32, 'shadow.snap', '#000000dd', None, 6),
}

#: The mode ``elevate`` reports where translucency cannot be trusted: no
#: shadow and no stand-in (DP-6587).
FLAT = 'none'

_PROP = 'foammeshElevation'


# -- tokens, with fallbacks ------------------------------------------------

def parse_colour(text: str | None) -> QColor | None:
    """``#rrggbb`` or ``#rrggbbaa`` (CSS order; Qt's own parser reads the
    8-digit form as ``#aarrggbb``, which is not what the themes say)."""
    if not text or not text.startswith('#'):
        return None
    digits = text[1:]
    try:
        if len(digits) == 6:
            return QColor(int(digits[0:2], 16), int(digits[2:4], 16), int(digits[4:6], 16))
        if len(digits) == 8:
            return QColor(int(digits[0:2], 16), int(digits[2:4], 16),
                          int(digits[4:6], 16), int(digits[6:8], 16))
    except ValueError:
        return None
    return None


def token(name: str, fallback: str | None = None) -> str | None:
    """The running theme's token ``name``, else ``fallback``."""
    try:
        from .patch_palette import live_tokens
        tokens = live_tokens()
        if tokens is not None:
            return tokens.value(name)
    except Exception:  # noqa: BLE001 - no theme, or a token MF0 has not added yet
        pass
    return fallback


def _metric(name: str, default: int) -> int:
    from . import metrics
    return int(getattr(metrics, name, default))


def level_spec(level: str):
    try:
        return LEVELS[level]
    except KeyError:
        raise ValueError(f'unknown elevation level: {level}') from None


def level_margins(level: str) -> tuple[int, int, int, int]:
    """(left, top, right, bottom) the ring needs around the panel, in px."""
    dx, dy, blur = level_spec(level)[:3]
    return (max(0, blur - dx), max(0, blur - dy),
            max(0, blur + dx), max(0, blur + dy))


def level_radius(level: str) -> int:
    spec = level_spec(level)
    if spec[5] is None:
        from .smooth_corners import RADIUS
        return RADIUS
    return _metric(spec[5], spec[6])


def shadow_colour(level: str) -> QColor:
    spec = level_spec(level)
    return parse_colour(token(spec[3], spec[4])) or parse_colour(spec[4])


# -- the runtime probe -----------------------------------------------------

def _remote_session() -> bool:
    if not sys.platform.startswith('win'):
        return False
    try:
        import ctypes
        return bool(ctypes.windll.user32.GetSystemMetrics(0x1000))   # SM_REMOTESESSION
    except Exception:  # noqa: BLE001
        return False


def _software_gl() -> bool:
    return (os.environ.get('QT_OPENGL', '').lower() == 'software'
            or os.environ.get('QT_QUICK_BACKEND', '').lower() == 'software'
            or os.environ.get('LIBGL_ALWAYS_SOFTWARE', '') not in ('', '0'))


def probe_translucency(host: QWidget | None = None) -> bool:
    """Can a translucent surface be trusted here?

    False for: ``FOAMMESH_FLAT_ELEVATION``, a software GL or remote session, a
    platform without alpha windows, and a ``host`` that is (or sits inside) a
    GL or native-window surface that cannot blend a child with its pixels.
    """
    if os.environ.get('FOAMMESH_FLAT_ELEVATION', '') not in ('', '0'):
        return False
    if _software_gl() or _remote_session():
        return False
    if QGuiApplication.platformName() in ('minimal', 'vnc', 'eglfs', 'linuxfb'):
        return False
    widget = host
    while widget is not None:
        if widget.testAttribute(Qt.WidgetAttribute.WA_NativeWindow) and not widget.isWindow():
            return False
        if 'OpenGL' in type(widget).__name__ or 'VTK' in type(widget).__name__:
            return False
        widget = widget.parentWidget()
    return True


# -- the painted ring ------------------------------------------------------

_RING_CACHE: dict = {}


def _smoothstep(t: float) -> float:
    t = min(1.0, max(0.0, t))
    return t * t * (3 - 2 * t)


def ring_pixmap(level: str, dpr: float = 1.0, colour: QColor | None = None,
                radius: int | None = None) -> QPixmap:
    """The cached, pre-blurred 9-slice source for ``level`` at ``dpr``.

    A rounded core fades outward over the level's blur width. Corner size is
    ``blur + radius`` px; one centre pixel is stretched.
    """
    blur = level_spec(level)[2]
    colour = colour or shadow_colour(level)
    radius = level_radius(level) if radius is None else radius
    key = (level, round(dpr, 2), colour.rgba(), radius)
    cached = _RING_CACHE.get(key)
    if cached is not None:
        return cached
    m = int(math.ceil(blur * dpr))
    r = int(math.ceil(radius * dpr))
    side = 2 * (m + r) + 2
    image = QImage(side, side, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
    painter.setPen(Qt.PenStyle.NoPen)
    core = QRectF(m, m, side - 2 * m, side - 2 * m)
    base = colour.alphaF()
    for i in range(m, -1, -1):             # outermost first, inner layers overwrite
        step = QColor(colour)
        step.setAlphaF(base * (1.0 - _smoothstep(i / m if m else 0.0)))
        painter.setBrush(step)
        painter.drawRoundedRect(core.adjusted(-i, -i, i, i), r + i, r + i)
    painter.end()
    pixmap = QPixmap.fromImage(image)
    pixmap.setDevicePixelRatio(1.0)
    if len(_RING_CACHE) > 64:
        _RING_CACHE.clear()
    _RING_CACHE[key] = pixmap
    return pixmap


def paint_ring(painter: QPainter, level: str, panel: QRectF, dpr: float = 1.0) -> None:
    """Paint ``level``'s shadow ring for a panel occupying ``panel``."""
    dx, dy, blur = level_spec(level)[:3]
    pixmap = ring_pixmap(level, dpr)
    corner = blur + level_radius(level)                   # logical px
    shadow = panel.translated(dx, dy)
    outer = shadow.adjusted(-blur, -blur, blur, blur)
    side = pixmap.width()                                  # device px
    cs = min(corner * dpr, side / 2 - 1)
    xs = (0.0, cs, side - cs, float(side))
    ox = (outer.left(), outer.left() + corner, outer.right() - corner, outer.right())
    oy = (outer.top(), outer.top() + corner, outer.bottom() - corner, outer.bottom())
    if ox[2] < ox[1] or oy[2] < oy[1]:                     # panel smaller than two corners
        return
    painter.save()
    for row in range(3):
        for col in range(3):
            target = QRectF(ox[col], oy[row], ox[col + 1] - ox[col], oy[row + 1] - oy[row])
            source = QRectF(xs[col], xs[row], xs[col + 1] - xs[col], xs[row + 1] - xs[row])
            if target.width() > 0 and target.height() > 0:
                painter.drawPixmap(target, pixmap, source)
    painter.restore()


# -- the handle ------------------------------------------------------------

class Elevation:
    """What ``elevate`` did to a widget. ``mode`` is ``'window'`` (translucent
    top-level), ``'ring'`` (sibling ring behind a child) or ``'none'``
    (``FLAT``: translucency cannot be trusted, so nothing is drawn)."""

    def __init__(self, widget, level, mode, margins=(0, 0, 0, 0)):
        self._widget = weakref.ref(widget)
        self.level = level
        self.mode = mode
        self.margins = margins
        self._parts: list = []
        self._restore: list = []

    @property
    def widget(self):
        return self._widget()

    def remove(self) -> None:
        for part in self._parts:
            try:
                part.deleteLater()
            except RuntimeError:
                pass
        self._parts.clear()
        for undo in self._restore:
            try:
                undo()
            except RuntimeError:
                pass
        self._restore.clear()
        widget = self.widget
        if widget is not None:
            try:
                widget.setProperty(_PROP, None)
            except RuntimeError:
                pass
            _HANDLES.pop(widget, None)


_HANDLES: 'weakref.WeakKeyDictionary' = weakref.WeakKeyDictionary()


def current(widget) -> Elevation | None:
    return _HANDLES.get(widget)


class _WindowRing(QObject):
    """Event filter: paints the ring, then the rounded panel, under a
    translucent top-level before its own paint runs."""

    def __init__(self, widget, level, paint_panel, contents=None):
        super().__init__(widget)
        self._level = level
        self._panel = paint_panel
        self._margins = level_margins(level)
        #: DP-6602. The contents margins the window must keep (its own plus
        #: the ring's), so its layout stays on the painted panel.
        self._contents = contents

    def keep_margins(self, watched) -> None:
        """DP-6602. Put the ring back into the contents margins when a
        style change took it out.

        A ``QFrame`` recomputes its contents margins from its frame on every
        style change; while the window is smaller than the ring (a parented
        popup is 100 x 30 until it is first sized) that round trip comes
        back as the bare frame, 0,0,0,0, and the layout then starts 20 px
        left of the painted card. MEASURED live on the Save view popover.
        """
        if self._contents is None:
            return
        current = watched.contentsMargins()
        wanted = self._contents
        if (current.left(), current.top(), current.right(),
                current.bottom()) != wanted:
            watched.setContentsMargins(*wanted)

    def eventFilter(self, watched, event):
        if event.type() in (QEvent.Type.Show, QEvent.Type.Polish,
                            QEvent.Type.LayoutRequest) \
                and watched.isWidgetType():
            self.keep_margins(watched)
        if event.type() == QEvent.Type.Paint and watched.isWidgetType():
            left, top, right, bottom = self._margins
            panel = QRectF(watched.rect()).adjusted(left, top, -right, -bottom)
            with QPainter(watched) as painter:
                painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
                paint_ring(painter, self._level, panel, watched.devicePixelRatioF())
                if self._panel:
                    fill = parse_colour(token('overlay.popover', None)) \
                        or watched.palette().window().color()
                    edge = parse_colour(token('border.default', None)) \
                        or watched.palette().mid().color()
                    painter.setBrush(fill)
                    painter.setPen(edge)
                    radius = level_radius(self._level)
                    painter.drawRoundedRect(panel.adjusted(0.5, 0.5, -0.5, -0.5), radius, radius)
        return False


class _RingBehind(QWidget):
    """A transparent sibling stacked under ``target`` that paints its ring."""

    def __init__(self, target: QWidget, level: str):
        super().__init__(target.parentWidget())
        self._target = target
        self._level = level
        self._m = level_margins(level)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.setObjectName('foammeshElevationRing')
        target.installEventFilter(self)
        self.sync()

    def sync(self):
        target = self._target
        left, top, right, bottom = self._m
        self.setGeometry(target.geometry().adjusted(-left, -top, right, bottom))
        self.stackUnder(target)
        self.setVisible(target.isVisible())

    def eventFilter(self, watched, event):
        if watched is self._target and event.type() in (
                QEvent.Type.Move, QEvent.Type.Resize, QEvent.Type.Show,
                QEvent.Type.Hide, QEvent.Type.ZOrderChange, QEvent.Type.ParentChange):
            self.sync()
        return False

    def paintEvent(self, _event):
        left, top, right, bottom = self._m
        panel = QRectF(self.rect()).adjusted(left, top, -right, -bottom)
        with QPainter(self) as painter:
            paint_ring(painter, self._level, panel, self.devicePixelRatioF())


def elevate(widget: QWidget, level: str, *, paint_panel: bool = True) -> Elevation:
    """Give ``widget`` the shadow of ``level`` and return the handle.

    Idempotent: elevating again replaces the first elevation. Never installs a
    graphics effect.

    * A top-level ``widget`` becomes frameless and translucent, its contents
      margins grow by the ring width, and the ring (plus, with
      ``paint_panel``, the rounded panel) is painted under its own paint.
      Call it before ``show()`` (a visible window is re-shown).
    * A child ``widget`` gets a ring sibling behind it, so the *host* must
      leave the margin free.
    * Where the probe fails (for a child: ``probe_translucency`` of its
      parent) the mode is ``FLAT`` and nothing is added or drawn (DP-6587).
    """
    level_spec(level)
    previous = _HANDLES.get(widget)
    if previous is not None:
        previous.remove()
    if widget.isWindow():
        return _elevate_window(widget, level, paint_panel)
    if probe_translucency(widget.parentWidget()):
        handle = Elevation(widget, level, 'ring', level_margins(level))
        handle._parts.append(_RingBehind(widget, level))
    else:
        handle = Elevation(widget, level, FLAT)
    _HANDLES[widget] = handle
    widget.setProperty(_PROP, level)
    return handle


def _elevate_window(widget, level, paint_panel):
    if not probe_translucency():
        handle = Elevation(widget, level, FLAT)
        _HANDLES[widget] = handle
        widget.setProperty(_PROP, level)
        return handle
    margins = level_margins(level)
    handle = Elevation(widget, level, 'window', margins)
    was_visible = widget.isVisible()
    old_margins = widget.contentsMargins()
    old_flags = widget.windowFlags()
    widget.setWindowFlag(Qt.WindowType.FramelessWindowHint, True)
    widget.setWindowFlag(Qt.WindowType.NoDropShadowWindowHint, True)
    widget.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
    contents = (old_margins.left() + margins[0], old_margins.top() + margins[1],
                old_margins.right() + margins[2],
                old_margins.bottom() + margins[3])
    # DP-6602. A window smaller than its margins has no contents rect, and a
    # QFrame drops margins it cannot hold at its next style change: make it
    # big enough to hold the ring first (its layout sizes it at the show).
    least_w = contents[0] + contents[2] + 1
    least_h = contents[1] + contents[3] + 1
    if widget.width() < least_w or widget.height() < least_h:
        widget.resize(max(widget.width(), least_w),
                      max(widget.height(), least_h))
    widget.setContentsMargins(*contents)
    filt = _WindowRing(widget, level, paint_panel, contents)
    widget.installEventFilter(filt)
    handle._parts.append(filt)

    def undo():
        widget.removeEventFilter(filt)
        widget.setContentsMargins(old_margins)
        widget.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, False)
        widget.setWindowFlags(old_flags)

    handle._restore.append(undo)
    if was_visible:
        widget.show()
    _HANDLES[widget] = handle
    widget.setProperty(_PROP, level)
    return handle
