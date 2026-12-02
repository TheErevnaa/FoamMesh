"""DP-6588. One rounded corner for every panel and toolbar over the 3D view.

User decision 2026-12-02: every panel that floats over the 3D view has the
same corner, a 6 px radius cut and drawn by this one routine, smooth rather
than stair-stepped, in both themes, on Windows and Linux, and the 3D view is
rendered exactly as before.

Why a corner needs more than a mask. The 3D view is a native OpenGL window
and each floating panel is a native window over it. A native window cannot
be see-through, so its outline is a 1-bit mask (``QWidget.setMask``): a pixel
is in or out. A style sheet's anti-aliased ``border-radius`` paints the edge
pixels only partly, and the part it leaves is not the view but the window's
own undrawn ground (black dots); a mask that keeps only fully covered pixels
removes the dots but leaves a staircase.

What this module does instead:

* ``corner_region`` cuts the panel to the pixels the anti-aliased rounded
  rectangle covers at all (coverage > 0). The coverage is the exact area of
  each pixel inside the quarter circle (``corner_coverage``), computed
  analytically, so it is the same on every platform and every entry point.
* The pixels the outline covers only partly (the fringe, about 1 px wide) are
  painted by a small click-through child of the panel, a corner patch, as
  ``lerp(viewport background at that pixel, panel fill, coverage)``. The
  viewport background is reproduced from the renderer's own state and the
  very texture pixels it draws (``viewport_colour_at``). The panel itself
  fills its whole rectangle square (``border-radius: 0``).

``smooth(widget, fill=..., view=...)`` does both for a panel with one call.
A mask owned by another widget (the console card is cut out of its
splitter's mask) uses ``corner_region`` / ``corner_cut`` and ``paint_corner``
directly.

Accepted limit (user decision 2026-12-02): where the model passes directly
behind a corner, the ~1 px fringe shows the viewport *background* blended
with the panel fill, not the model, since a native window cannot read the
GL frame under it. On a high-DPI screen the mask and the fringe are in
logical pixels (one logical pixel is ``devicePixelRatio`` device pixels).
"""
from __future__ import annotations

import math
import weakref
from functools import lru_cache
from typing import Callable, Optional, Sequence, Union

from shiboken6 import isValid
from PySide6.QtCore import QEvent, QObject, QPoint, QRect, Qt
from PySide6.QtGui import QColor, QPainter, QRegion
from PySide6.QtWidgets import QWidget

#: The one radius for panels and toolbars over the 3D view (DP-6588).
RADIUS = 6

#: Corner order everywhere in this module: top-left, top-right,
#: bottom-right, bottom-left (the CSS order).
TOP_LEFT, TOP_RIGHT, BOTTOM_RIGHT, BOTTOM_LEFT = 0, 1, 2, 3
_CORNER_NAMES = {'tl': 0, 'tr': 1, 'br': 2, 'bl': 3,
                 'top-left': 0, 'top-right': 1, 'bottom-right': 2,
                 'bottom-left': 3}

#: Object names of what ``smooth`` leaves on a widget.
HANDLE_NAME = 'smoothCorners'
PATCH_NAME = 'smoothCornerPatch'

#: A coverage at or below this is zero (float noise of the exact area).
_EPS = 1e-9

Radii = Union[int, Sequence[int]]
FillSource = Union[str, QColor, Callable[[], QColor]]


# -- coverage ------------------------------------------------------------- #

def _area_under(r: float, t: float) -> float:
    """Integral of sqrt(r^2 - s^2) ds from 0 to t (0 <= t <= r)."""
    t = min(max(t, 0.0), r)
    return 0.5 * (t * math.sqrt(max(r * r - t * t, 0.0))
                  + r * r * math.asin(t / r))


def _pixel_coverage(r: int, col: int, row: int) -> float:
    """Exact area of pixel (*col*, *row*) of the top-left corner square that
    lies inside the circle of radius *r* centred on (r, r)."""
    def x_at(depth: float) -> float:
        # Where the outline is *depth* below the top edge: g(x) = depth.
        depth = min(max(depth, 0.0), float(r))
        return r - math.sqrt(max(r * r - (r - depth) ** 2, 0.0))

    a, b = float(col), float(col + 1)
    lo = max(a, x_at(row + 1))           # left of this the pixel is outside
    hi = min(b, x_at(row))               # right of this it is fully inside
    area = 0.0
    if hi > lo:
        # integrand: (row + 1 - r) + sqrt(r^2 - (r - x)^2), t = r - x
        area += (row + 1 - r) * (hi - lo)
        area += _area_under(r, r - lo) - _area_under(r, r - hi)
    full_from = max(a, x_at(row))
    if b > full_from:
        area += b - full_from
    return min(max(area, 0.0), 1.0)


@lru_cache(maxsize=None)
def _coverage_table(r: int) -> tuple:
    table = []
    for row in range(r):
        line = []
        for col in range(r):
            c = _pixel_coverage(r, col, row)
            if c <= _EPS:
                c = 0.0
            elif c >= 1.0 - _EPS:
                c = 1.0
            line.append(c)
        table.append(tuple(line))
    return tuple(table)


def corner_coverage(r: int) -> list:
    """Coverage 0..1 of each pixel of the top-left *r* x *r* corner square:
    ``[row][col]``, row 0 at the top. Exact area, computed once per radius.
    The other corners are its mirror images (``corner_coverage_at``)."""
    return [list(line) for line in _coverage_table(int(r))]


def corner_coverage_at(r: int, corner, x: int, y: int) -> float:
    """Coverage of pixel (*x*, *y*) of *corner*'s own *r* x *r* square,
    (0, 0) at that square's top-left."""
    corner = _corner_index(corner)
    table = _coverage_table(int(r))
    if corner in (TOP_RIGHT, BOTTOM_RIGHT):
        x = r - 1 - x
    if corner in (BOTTOM_RIGHT, BOTTOM_LEFT):
        y = r - 1 - y
    return table[y][x]


@lru_cache(maxsize=None)
def _insets(r: int) -> tuple:
    """Per row of the top-left square, how many pixels from the outer edge
    have zero coverage (the mask cuts them)."""
    out = []
    for line in _coverage_table(r):
        n = 0
        while n < r and line[n] == 0.0:
            n += 1
        out.append(n)
    return tuple(out)


@lru_cache(maxsize=None)
def _fringe(r: int, corner: int) -> tuple:
    """((x, y, coverage), ...) of the partly covered pixels of *corner*'s
    square, in that square's own coordinates."""
    out = []
    for y in range(r):
        for x in range(r):
            c = corner_coverage_at(r, corner, x, y)
            if 0.0 < c < 1.0:
                out.append((x, y, c))
    return tuple(out)


# -- radii and regions ---------------------------------------------------- #

def _corner_index(corner) -> int:
    if isinstance(corner, str):
        return _CORNER_NAMES[corner.lower()]
    corner = int(corner)
    if corner not in (0, 1, 2, 3):
        raise ValueError(f'corner must be 0..3, got {corner}')
    return corner


def normalise_radii(radii: Optional[Radii] = None) -> tuple:
    """``None`` -> four ``RADIUS``; an int -> four of it; else four ints."""
    if radii is None:
        return (RADIUS,) * 4
    if isinstance(radii, (int, float)):
        return (max(0, int(radii)),) * 4
    values = tuple(max(0, int(v)) for v in radii)
    if len(values) != 4:
        raise ValueError('radii are (top-left, top-right, bottom-right, '
                         'bottom-left)')
    return values


def clamp_radii(width: int, height: int, radii: Optional[Radii] = None) -> tuple:
    """The radii a *width* x *height* rectangle can take: each at most half
    its short side (rounded down), so corners never overlap; a pill passes
    ``height // 2``."""
    limit = max(0, min(int(width), int(height)) // 2)
    return tuple(min(r, limit) for r in normalise_radii(radii))


@lru_cache(maxsize=512)
def _region_rects(width: int, height: int, radii: tuple) -> tuple:
    tl, tr, br, bl = radii
    rows = []                                  # (y, left, right) runs
    top = max(tl, tr)
    bottom = max(br, bl)
    ins_tl, ins_tr, ins_br, ins_bl = (_insets(r) for r in radii)
    for y in range(min(top, height)):
        left = ins_tl[y] if y < tl else 0
        right = ins_tr[y] if y < tr else 0
        rows.append((y, left, right))
    middle_end = height - bottom
    rects = []
    if middle_end > top:
        rects.append((0, top, width, middle_end - top))
    for k in range(bottom):
        y = height - 1 - k
        if y < top:
            break
        left = ins_bl[k] if k < bl else 0
        right = ins_br[k] if k < br else 0
        rows.append((y, left, right))
    for y, left, right in rows:
        if width - left - right > 0:
            rects.append((left, y, width - left - right, 1))
    return tuple(rects)


def corner_region(width: int, height: int,
                  radii: Optional[Radii] = None) -> QRegion:
    """The mask of a *width* x *height* panel with rounded corners.

    *radii* are (top-left, top-right, bottom-right, bottom-left), 0 for a
    square corner; ``None`` is ``RADIUS`` on all four, an int is all four.
    The region keeps every pixel the anti-aliased rounded rectangle covers
    at all (``corner_coverage`` > 0) and cuts only pixels it does not touch.
    Deterministic: the same staircase for the same radius everywhere.
    """
    width, height = int(width), int(height)
    if width <= 0 or height <= 0:
        return QRegion()
    radii = clamp_radii(width, height, radii)
    if not any(radii):
        return QRegion(0, 0, width, height)
    region = QRegion()
    for x, y, w, h in _region_rects(width, height, radii):
        region = region.united(QRect(x, y, w, h))
    return region


def corner_cut(r: int, corner) -> QRegion:
    """The pixels ``corner_region`` removes from *corner*'s *r* x *r*
    square, relative to that square's top-left: for a mask that is built
    by subtraction from a larger one (the console card's)."""
    r = int(r)
    corner = _corner_index(corner)
    cut = QRegion()
    for y in range(r):
        for x in range(r):
            if corner_coverage_at(r, corner, x, y) == 0.0:
                cut = cut.united(QRect(x, y, 1, 1))
    return cut


def corner_rect(width: int, height: int, r: int, corner) -> QRect:
    """*corner*'s *r* x *r* square inside a *width* x *height* rectangle."""
    corner = _corner_index(corner)
    x = 0 if corner in (TOP_LEFT, BOTTOM_LEFT) else int(width) - r
    y = 0 if corner in (TOP_LEFT, TOP_RIGHT) else int(height) - r
    return QRect(x, y, r, r)


# -- painting the fringe -------------------------------------------------- #

def blend(background: QColor, fill: QColor, coverage: float) -> QColor:
    """``lerp(background, fill, coverage)`` per channel, rounded, opaque."""
    c = min(max(float(coverage), 0.0), 1.0)
    return QColor(
        int(round(background.red() + (fill.red() - background.red()) * c)),
        int(round(background.green()
                  + (fill.green() - background.green()) * c)),
        int(round(background.blue() + (fill.blue() - background.blue()) * c)))


def paint_corner(painter: QPainter, rect: QRect, corner, fill: QColor,
                 bg_colour_fn: Callable[[int, int], QColor]) -> None:
    """Paint the fringe of one rounded corner.

    *rect* is the corner's r x r square in *painter*'s coordinates (r is its
    width). Only the partly covered pixels are painted, each as
    ``blend(bg_colour_fn(x, y), fill, coverage)`` where (x, y) is that pixel
    in *painter*'s coordinates; fully covered pixels are left to whatever
    the panel paints, and uncovered ones are outside the mask.
    """
    r = int(rect.width())
    if r <= 0:
        return
    corner = _corner_index(corner)
    fill = QColor(fill)
    ox, oy = rect.x(), rect.y()
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)
    painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
    for x, y, c in _fringe(r, corner):
        px, py = ox + x, oy + y
        painter.fillRect(QRect(px, py, 1, 1),
                         blend(QColor(bg_colour_fn(px, py)), fill, c))
    painter.restore()


# -- the viewport background ---------------------------------------------- #

def _owner_of_renderer(widget: Optional[QWidget]):
    """The nearest widget at or above *widget* that answers ``renderer()``
    (the viewport's ``RenderingWidget``)."""
    w = widget
    while w is not None and isValid(w):
        method = getattr(w, 'renderer', None)
        if callable(method):
            try:
                renderer = method()
            except Exception:                              # noqa: BLE001
                renderer = None
            if renderer is not None:
                return w, renderer
        w = w.parentWidget()
    return None, None


def _token_spec():
    from .elevation import token
    names = ('viewport.centre', 'viewport.mid', 'viewport.edge')
    values = [token(name, None) for name in names]
    if all(values):
        return ('radial', tuple(v[:7] for v in values))
    mid = token('viewport.mid', None) or token('viewport.bottom', None)
    colour = QColor(mid[:7]) if mid else QColor(42, 48, 57)
    return ('solid', (colour.redF(), colour.greenF(), colour.blueF()))


def viewport_sampler(view: Optional[QWidget]
                     ) -> Callable[[int, int], QColor]:
    """A function (x, y) -> QColor of the 3D view's background at pixel
    (x, y) of *view* (top-left origin), resolved once.

    The colour comes from what the renderer paints now
    (``vtk_theme.background_spec``: the token radial texture, a picked
    two-colour gradient, or a plain colour), sampled the way OpenGL samples
    the texture over the renderer's viewport. *view* is the viewport widget
    or any widget inside it; without a renderer it falls back to the running
    theme's radial over *view*'s rectangle.
    """
    from .vtk_theme import background_rgb_at, background_spec
    owner, renderer = _owner_of_renderer(view)
    spec = None
    left = top = 0
    width = height = 1
    if renderer is not None:
        try:
            spec = background_spec(renderer)
        except Exception:                                  # noqa: BLE001
            spec = None
    if spec is not None and owner is not None:
        total_w, total_h = max(1, owner.width()), max(1, owner.height())
        try:
            vx0, vy0, vx1, vy1 = renderer.GetViewport()
        except Exception:                                  # noqa: BLE001
            vx0, vy0, vx1, vy1 = 0.0, 0.0, 1.0, 1.0
        left = int(round(vx0 * total_w))
        top = int(round((1.0 - vy1) * total_h))
        width = max(1, int(round((vx1 - vx0) * total_w)))
        height = max(1, int(round((vy1 - vy0) * total_h)))
        if owner is not view:
            shift = view.mapTo(owner, QPoint(0, 0))
            left -= shift.x()
            top -= shift.y()
    else:
        spec = _token_spec()
        if view is not None and isValid(view):
            width, height = max(1, view.width()), max(1, view.height())

    def sample(x: int, y: int) -> QColor:
        rgb = background_rgb_at(spec, int(x) - left, int(y) - top,
                                width, height)
        return QColor(*rgb)

    return sample


def viewport_colour_at(view_widget: Optional[QWidget], point) -> QColor:
    """The 3D view's background colour at *point* (a ``QPoint`` or (x, y)
    pixel of *view_widget*), as the renderer draws it (``viewport_sampler``)."""
    if isinstance(point, (tuple, list)):
        x, y = point
    else:
        x, y = point.x(), point.y()
    return viewport_sampler(view_widget)(int(x), int(y))


# -- smooth(): one call per panel ----------------------------------------- #

_handles: list = []                 # weakrefs to the live handles
_hooked_manager = None              # weakref to the theme manager hooked


def _resolve_fill(fill: FillSource) -> QColor:
    if isinstance(fill, QColor):
        return QColor(fill)
    if isinstance(fill, str):
        if fill.startswith('#'):
            return QColor(fill[:7])
        from .icons import theme_colour
        return QColor(theme_colour(fill))
    return QColor(fill())


def refresh_all() -> int:
    """Repaint every smoothed panel (a theme change, a picked background).
    Answers how many are live."""
    live = []
    for ref in _handles:
        handle = ref()
        if handle is None or not handle.alive():
            continue
        handle.refresh()
        live.append(ref)
    _handles[:] = live
    return len(live)


def _hook_theme_changes() -> None:
    global _hooked_manager
    try:
        from foammesh.app import app
        manager = getattr(app, 'themeManager', None)
    except Exception:  # noqa: BLE001 - tools and tests without the app
        return
    if manager is None or not hasattr(manager, 'themeChanged'):
        return
    if _hooked_manager is not None and _hooked_manager() is manager:
        return
    manager.themeChanged.connect(lambda *_a: refresh_all())
    try:
        _hooked_manager = weakref.ref(manager)
    except TypeError:
        _hooked_manager = lambda m=manager: m             # noqa: E731


class _CornerPatch(QWidget):
    """Paints one corner's fringe of its panel (DP-6588); never takes input."""

    def __init__(self, panel: QWidget, handle: 'SmoothCorners', corner: int):
        super().__init__(panel)
        self.setObjectName(PATCH_NAME)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.setAutoFillBackground(False)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._handle = weakref.ref(handle)
        self.corner = corner

    def paintEvent(self, _event) -> None:
        handle = self._handle()
        if handle is None or not handle.alive():
            return
        handle.paint_patch(self)


class SmoothCorners(QObject):
    """What ``smooth`` leaves on a panel: its mask and its corner patches."""

    def __init__(self, widget: QWidget):
        super().__init__(widget)
        self.setObjectName(HANDLE_NAME)
        self._widget = widget
        self._radii = (RADIUS,) * 4
        self._fill: FillSource = 'overlay.edge'
        self._view = None
        self._background = None
        self._watchedView = None
        self._patches: dict = {}
        self._maskKey = None
        self._removed = False
        widget.installEventFilter(self)
        _handles.append(weakref.ref(self))

    # -- configuration -------------------------------------------------- #

    def configure(self, radii, fill, view, background) -> None:
        self._radii = normalise_radii(radii)
        self._fill = fill
        self._view = view
        self._background = background
        self._maskKey = None
        self.refresh()

    def radii(self) -> tuple:
        """The radii asked for (before clamping to the panel's size)."""
        return self._radii

    def set_radii(self, radii: Optional[Radii]) -> None:
        """Change the corners: 0 makes a corner square (no cut, no patch),
        as when a panel docks, is pinned or sits against a window edge."""
        radii = normalise_radii(radii)
        if radii == self._radii:
            return
        self._radii = radii
        self._maskKey = None
        self.refresh()

    def set_fill(self, fill: FillSource) -> None:
        self._fill = fill
        self.refresh()

    def fill(self) -> QColor:
        return _resolve_fill(self._fill)

    def view(self) -> Optional[QWidget]:
        view = self._view
        if view is not None and not isinstance(view, QWidget) and callable(view):
            view = view()
        if view is None:
            owner, _r = _owner_of_renderer(
                self._widget.parentWidget() if self.alive() else None)
            view = owner
        if view is not None and not isValid(view):
            return None
        return view

    def patches(self) -> list:
        return [p for p in self._patches.values() if isValid(p)]

    def alive(self) -> bool:
        return (not self._removed and isValid(self)
                and isValid(self._widget))

    # -- work ----------------------------------------------------------- #

    def refresh(self) -> None:
        """Cut, place and repaint now: after a theme change, a fill change,
        a move over the view, or a change of the view's background."""
        if not self.alive():
            return
        self._watchView()
        self._applyMask()
        self._placePatches()
        for patch in self.patches():
            patch.update()

    def remove(self) -> None:
        """Take the mask and the patches off, and forget the panel."""
        if self._removed:
            return
        self._removed = True
        widget = self._widget
        for patch in list(self._patches.values()):
            if isValid(patch):
                patch.hide()
                patch.setParent(None)
                patch.deleteLater()
        self._patches.clear()
        watched = self._watchedView
        if watched is not None and isValid(watched):
            watched.removeEventFilter(self)
        self._watchedView = None
        if isValid(widget):
            widget.removeEventFilter(self)
            widget.clearMask()
        _handles[:] = [r for r in _handles
                       if r() is not None and r() is not self]
        if isValid(self):
            self.setParent(None)
            self.deleteLater()

    def _watchView(self) -> None:
        view = self.view()
        old = self._watchedView
        if view is old:
            return
        if old is not None and isValid(old):
            old.removeEventFilter(self)
        self._watchedView = view
        if view is not None and view is not self._widget:
            view.installEventFilter(self)

    def _applyMask(self) -> None:
        widget = self._widget
        w, h = widget.width(), widget.height()
        radii = clamp_radii(w, h, self._radii)
        key = (w, h, radii)
        if key == self._maskKey:
            return
        self._maskKey = key
        if not any(radii) or w <= 0 or h <= 0:
            widget.clearMask()
        else:
            widget.setMask(corner_region(w, h, radii))

    def _placePatches(self) -> None:
        widget = self._widget
        w, h = widget.width(), widget.height()
        radii = clamp_radii(w, h, self._radii)
        for corner, r in enumerate(radii):
            patch = self._patches.get(corner)
            if r <= 0:
                if patch is not None:
                    if isValid(patch):
                        patch.hide()
                        patch.setParent(None)
                        patch.deleteLater()
                    del self._patches[corner]
                continue
            if patch is None or not isValid(patch):
                patch = _CornerPatch(widget, self, corner)
                self._patches[corner] = patch
            rect = corner_rect(w, h, r, corner)
            if patch.geometry() != rect:
                patch.setGeometry(rect)
            if not patch.isVisibleTo(widget):
                patch.show()
            patch.raise_()

    def _raisePatches(self) -> None:
        for patch in self.patches():
            patch.raise_()

    def background_sampler(self, patch: QWidget) -> Callable[[int, int], QColor]:
        """(x, y) in *patch* -> the viewport background behind that pixel."""
        view = self.view()
        custom = self._background
        if view is not None:
            if view is patch or view.isAncestorOf(patch):
                origin = patch.mapTo(view, QPoint(0, 0))
            else:
                origin = view.mapFromGlobal(patch.mapToGlobal(QPoint(0, 0)))
        else:
            origin = patch.mapToGlobal(QPoint(0, 0))
        ox, oy = origin.x(), origin.y()
        if custom is not None:
            return lambda x, y: QColor(custom(QPoint(ox + x, oy + y)))
        sample = viewport_sampler(view)
        return lambda x, y: sample(ox + x, oy + y)

    def paint_patch(self, patch: '_CornerPatch') -> None:
        r = patch.width()
        painter = QPainter(patch)
        try:
            paint_corner(painter, QRect(0, 0, r, r), patch.corner,
                         self.fill(), self.background_sampler(patch))
        finally:
            painter.end()

    def eventFilter(self, watched, event):
        if self._removed or not isValid(self) or not isValid(self._widget):
            return False
        kind = event.type()
        if watched is self._widget:
            if kind == QEvent.Type.Resize:
                self.refresh()
            elif kind == QEvent.Type.Move:
                for patch in self.patches():
                    patch.update()
            elif kind in (QEvent.Type.Show, QEvent.Type.ParentChange):
                self.refresh()
            elif kind == QEvent.Type.ChildAdded:
                child = event.child()
                if not (isinstance(child, QWidget)
                        and child.objectName() == PATCH_NAME):
                    self._raisePatches()
        elif watched is self._watchedView:
            if kind in (QEvent.Type.Resize, QEvent.Type.Show):
                for patch in self.patches():
                    patch.update()
        return False


def smooth(widget: QWidget, *, radii: Optional[Radii] = None,
           fill: FillSource, view=None,
           background: Optional[Callable[[QPoint], QColor]] = None
           ) -> SmoothCorners:
    """Give *widget* the one smooth rounded outline (DP-6588).

    *radii*: ``None`` (``RADIUS`` on all four), an int, or (top-left,
    top-right, bottom-right, bottom-left); 0 is a square corner.
    *fill*: the colour the panel fills its rectangle with -- a token name
    (``'overlay.edge'``), ``'#rrggbb'``, a ``QColor`` or a function answering
    a ``QColor``; read at every paint, so a token follows the theme.
    *view*: the 3D viewport widget (or a function answering it); ``None``
    finds the nearest ancestor of *widget* that has ``renderer()``.
    *background*: overrides the viewport colour, ``f(QPoint in view
    coordinates) -> QColor`` (tests, special grounds).

    The widget is kept masked by ``corner_region`` on every resize, and up
    to four click-through corner patches paint its fringe. The widget should
    fill its whole rectangle square in *fill*. Called again on the same
    widget it replaces the settings; it never stacks.
    """
    handle = widget.findChild(QObject, HANDLE_NAME,
                              Qt.FindChildOption.FindDirectChildrenOnly)
    if not isinstance(handle, SmoothCorners) or not handle.alive():
        handle = SmoothCorners(widget)
    _hook_theme_changes()
    handle.configure(radii, fill, view, background)
    return handle


def handle_of(widget: QWidget) -> Optional[SmoothCorners]:
    """The ``smooth`` handle on *widget*, or None."""
    handle = widget.findChild(QObject, HANDLE_NAME,
                              Qt.FindChildOption.FindDirectChildrenOnly)
    return handle if isinstance(handle, SmoothCorners) else None
