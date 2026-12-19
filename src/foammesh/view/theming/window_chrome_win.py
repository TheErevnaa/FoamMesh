"""Windows: FoamMesh's own title bar in place of the native caption.

The window keeps every style a normal Windows window has (``WS_CAPTION``,
``WS_THICKFRAME``, the system menu and the minimise and maximise boxes), so
Windows still gives it the resize borders, the shadow, the Windows 11 rounded
corners, the minimise/maximise/restore animations, Aero Snap and Win+arrows.
Only the caption's *area* is handed to the client:

* ``WM_NCCALCSIZE``: ``DefWindowProc`` computes the client rectangle, then
  its top is put back to the window's top, so the left, right and bottom
  borders stay the system's and the caption is gone. A maximised window
  reaches past its monitor by the frame thickness on every side; there the
  top is moved down by that thickness (read from ``DefWindowProc``'s own left
  inset, so it follows the DPI), and an auto-hide taskbar's edge is left two
  pixels free so the taskbar can still be revealed.
* ``WM_NCHITTEST``: the top strip of the bar resizes (``HTTOP``), the bar's
  empty space is ``HTCAPTION`` (move, snap, double-click maximise, the system
  menu on right-click) and the maximise button is ``HTMAXBUTTON``, which is
  what makes Windows 11 offer its snap layouts on hover. Minimise, close, the
  icon and the menus stay ``HTCLIENT`` and are ordinary Qt widgets.
* Over ``HTMAXBUTTON`` Qt gets no mouse events, so the hover and pressed
  drawing and the click are driven here from the ``WM_NC*`` mouse messages.

Qt's custom-margins property (``_q_windowsCustomMargins``) was tried first
and is not used. MEASURED 2 December 2026, PySide6 6.11.1, Windows 11 at
100 %: set on ``windowHandle()`` after ``winId()`` it changed nothing (Qt
reads it only when the native window is made); set and followed by
``QWindow.destroy()`` / ``create()`` it did take the caption away, but Qt
then reported a client 31 px shorter than the real one (269 for 300), and
maximised the client started 8 px above the monitor's top. It is also one
fixed number of pixels, so a DPI change would make it wrong, and recreating
the native window under native children is not safe in this application.

A title bar that has become a native child window (Qt's native-sibling rule
makes the menu widget native once the GL viewport is; MEASURED, a native
child in the central widget made the menu widget native too) gets the hit
test first; an application-wide native event filter answers
``HTTRANSPARENT`` for it, and for its native children, wherever the
top-level would not answer ``HTCLIENT``, so Windows asks the top-level.

Qt keeps one set of frame margins and uses it for the restored rectangle
too, and a maximised window's top margin here differs from a restored one's
by the frame thickness, so ``QWidget.normalGeometry()`` and
``saveGeometry()`` are off by that much while maximised:
:meth:`WindowsChrome.normal_geometry` and :meth:`WindowsChrome.save_geometry`
put it right.

Everything here is a no-op off Windows and never raises from an event: a
lost caption gesture is a cosmetic loss, an exception in a window procedure
is not.
"""
from __future__ import annotations

import logging
import sys

from foammesh.view.theming.host_tab import hosted_in_tab

logger = logging.getLogger(__name__)

# --- messages ---------------------------------------------------------------
WM_NCCALCSIZE = 0x0083
WM_NCHITTEST = 0x0084
WM_NCMOUSEMOVE = 0x00A0
WM_NCLBUTTONDOWN = 0x00A1
WM_NCLBUTTONUP = 0x00A2
WM_NCLBUTTONDBLCLK = 0x00A3
WM_NCRBUTTONUP = 0x00A5
WM_NCMOUSELEAVE = 0x02A2
WM_SYSCOMMAND = 0x0112

# --- hit-test answers -------------------------------------------------------
HTTRANSPARENT = -1
HTNOWHERE = 0
HTCLIENT = 1
HTCAPTION = 2
HTSYSMENU = 3
HTMINBUTTON = 8
HTMAXBUTTON = 9
HTLEFT = 10
HTRIGHT = 11
HTTOP = 12
HTTOPLEFT = 13
HTTOPRIGHT = 14
HTBOTTOM = 15
HTBOTTOMLEFT = 16
HTBOTTOMRIGHT = 17
HTCLOSE = 20

#: What each region of the title bar answers to ``WM_NCHITTEST``.
REGION_HIT = {
    'caption': HTCAPTION,
    'maximize': HTMAXBUTTON,
    'icon': HTCLIENT,          # the bar opens the system menu itself
    'minimize': HTCLIENT,
    'close': HTCLIENT,
    'client': HTCLIENT,
    'outside': HTCLIENT,
}

#: The pixels an auto-hide taskbar's edge is left free when maximised.
AUTOHIDE_GAP = 2

_HANDLED = frozenset((
    WM_NCCALCSIZE, WM_NCHITTEST, WM_NCMOUSEMOVE, WM_NCLBUTTONDOWN,
    WM_NCLBUTTONUP, WM_NCLBUTTONDBLCLK, WM_NCRBUTTONUP, WM_NCMOUSELEAVE,
    WM_SYSCOMMAND))


# --- pure logic (tested on every platform's logic, Windows only at run) ----

def signed_word(value: int) -> int:
    """The low 16 bits of *value* as a signed short (``GET_X_LPARAM``)."""
    value &= 0xFFFF
    return value - 0x10000 if value & 0x8000 else value


def lparam_point(lparam: int) -> tuple[int, int]:
    """The screen point packed in a mouse message's ``LPARAM``. Signed, so a
    monitor left of or above the primary one gives negative coordinates."""
    return signed_word(lparam), signed_word(lparam >> 16)


def hit_test(*, default: int, point: tuple[int, int],
             window_rect: tuple[int, int, int, int],
             client_rect: tuple[int, int, int, int],
             maximized: bool, strip: int, bar_height: int,
             region_of) -> int:
    """The ``WM_NCHITTEST`` answer, all in physical screen pixels.

    *default* is ``DefWindowProc``'s answer (it knows the left, right and
    bottom borders, which stay non-client). *client_rect* is the client area
    on the screen, *strip* the height of the top resize strip, *bar_height*
    the bar's height in physical pixels and *region_of(x, y)* the bar's
    region at a point relative to the client's top-left corner.
    """
    x, y = point
    w_left, w_top, w_right, _w_bottom = window_rect
    c_left, c_top, c_right, c_bottom = client_rect
    top_band = (not maximized) and strip > 0 and y < w_top + strip
    if default not in (HTCLIENT, HTNOWHERE, HTCAPTION):
        if top_band and default == HTLEFT:
            return HTTOPLEFT
        if top_band and default == HTRIGHT:
            return HTTOPRIGHT
        return default
    if not (c_left <= x < c_right and c_top <= y < c_bottom):
        return default
    if top_band:
        if x < c_left + strip:
            return HTTOPLEFT
        if x >= c_right - strip:
            return HTTOPRIGHT
        return HTTOP
    if y >= c_top + bar_height:
        return HTCLIENT
    try:
        region = region_of(x - c_left, y - c_top)
    except Exception:                                    # noqa: BLE001
        return HTCLIENT
    return REGION_HIT.get(region, HTCLIENT)


def client_rect_for(original: tuple[int, int, int, int],
                    proposed: tuple[int, int, int, int], *,
                    maximized: bool, fallback_frame: int = 0,
                    autohide_edges=()) -> tuple[int, int, int, int]:
    """The client rectangle to answer ``WM_NCCALCSIZE`` with.

    *original* is the window rectangle Windows offered, *proposed* the client
    rectangle ``DefWindowProc`` made of it. Left, right and bottom are kept;
    the top goes back to the window's top. Maximised, the window reaches past
    the monitor by the frame thickness, which is ``DefWindowProc``'s left
    inset (*fallback_frame* when that inset is not positive), so the top
    moves down by that much; then each auto-hide taskbar edge is left
    ``AUTOHIDE_GAP`` pixels free.
    """
    left, _top, right, bottom = proposed
    top = original[1]
    if maximized:
        frame = proposed[0] - original[0]
        if frame <= 0:
            frame = fallback_frame
        top += max(frame, 0)
        if 'top' in autohide_edges:
            top += AUTOHIDE_GAP
        if 'bottom' in autohide_edges:
            bottom -= AUTOHIDE_GAP
        if 'left' in autohide_edges:
            left += AUTOHIDE_GAP
        if 'right' in autohide_edges:
            right -= AUTOHIDE_GAP
    return left, top, right, bottom


#: ``QWidget::saveGeometry``'s header: magic, major and minor version.
_GEOMETRY_MAGIC = 0x1D9D0CB
_NORMAL_RECT_OFFSET = 4 + 2 + 2 + 16     # after the header and the frame rect


def patch_saved_normal(data, normal):
    """*data* (``QWidget.saveGeometry()`` bytes) with its restored rectangle
    replaced by *normal* (a ``QRect``). The layout is Qt's: a big-endian
    ``quint32`` magic, two ``quint16`` versions, the frame ``QRect`` and the
    normal ``QRect``, each rect four ``qint32`` (left, top, right, bottom)."""
    import struct

    raw = bytes(data)
    if len(raw) < _NORMAL_RECT_OFFSET + 16:
        raise ValueError('saved geometry too short')
    if struct.unpack_from('>I', raw, 0)[0] != _GEOMETRY_MAGIC:
        raise ValueError('not a saved QWidget geometry')
    rect = struct.pack('>iiii', normal.left(), normal.top(),
                       normal.right(), normal.bottom())
    patched = raw[:_NORMAL_RECT_OFFSET] + rect + raw[_NORMAL_RECT_OFFSET + 16:]
    try:
        from PySide6.QtCore import QByteArray
        return QByteArray(patched)
    except ImportError:                                  # pragma: no cover
        return patched


# --- Win32 ------------------------------------------------------------------

_api = None


def _win32():
    """The ctypes bindings, made once (64-bit safe argument types)."""
    global _api
    if _api is not None:
        return _api
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.WinDLL('user32', use_last_error=True)
    shell32 = ctypes.WinDLL('shell32')
    LRESULT = ctypes.c_ssize_t

    class APPBARDATA(ctypes.Structure):
        _fields_ = [('cbSize', wintypes.DWORD), ('hWnd', wintypes.HWND),
                    ('uCallbackMessage', wintypes.UINT),
                    ('uEdge', wintypes.UINT), ('rc', wintypes.RECT),
                    ('lParam', wintypes.LPARAM)]

    class MONITORINFO(ctypes.Structure):
        _fields_ = [('cbSize', wintypes.DWORD), ('rcMonitor', wintypes.RECT),
                    ('rcWork', wintypes.RECT), ('dwFlags', wintypes.DWORD)]

    class TRACKMOUSEEVENT(ctypes.Structure):
        _fields_ = [('cbSize', wintypes.DWORD), ('dwFlags', wintypes.DWORD),
                    ('hwndTrack', wintypes.HWND),
                    ('dwHoverTime', wintypes.DWORD)]

    def bind(dll, name, res, *args):
        fn = getattr(dll, name)
        fn.restype = res
        fn.argtypes = list(args)
        return fn

    H, U, W, L = wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM
    get_style = getattr(user32, 'GetWindowLongPtrW', None) or user32.GetWindowLongW
    get_style.restype = ctypes.c_ssize_t
    get_style.argtypes = [H, ctypes.c_int]
    set_style = getattr(user32, 'SetWindowLongPtrW', None) or user32.SetWindowLongW
    set_style.restype = ctypes.c_ssize_t
    set_style.argtypes = [H, ctypes.c_int, ctypes.c_ssize_t]

    class Api:
        pass

    api = Api()
    api.ctypes = ctypes
    api.wintypes = wintypes
    api.RECT = wintypes.RECT
    api.POINT = wintypes.POINT
    api.MSG = wintypes.MSG
    api.APPBARDATA = APPBARDATA
    api.MONITORINFO = MONITORINFO
    api.TRACKMOUSEEVENT = TRACKMOUSEEVENT
    api.DefWindowProcW = bind(user32, 'DefWindowProcW', LRESULT, H, U, W, L)
    api.GetWindowRect = bind(user32, 'GetWindowRect', wintypes.BOOL, H, ctypes.POINTER(wintypes.RECT))
    api.GetClientRect = bind(user32, 'GetClientRect', wintypes.BOOL, H, ctypes.POINTER(wintypes.RECT))
    api.ClientToScreen = bind(user32, 'ClientToScreen', wintypes.BOOL, H, ctypes.POINTER(wintypes.POINT))
    api.ScreenToClient = bind(user32, 'ScreenToClient', wintypes.BOOL, H, ctypes.POINTER(wintypes.POINT))
    api.IsZoomed = bind(user32, 'IsZoomed', wintypes.BOOL, H)
    api.IsIconic = bind(user32, 'IsIconic', wintypes.BOOL, H)
    api.IsChild = bind(user32, 'IsChild', wintypes.BOOL, H, H)
    api.SetWindowPos = bind(user32, 'SetWindowPos', wintypes.BOOL, H, H,
                            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, U)
    api.GetWindowLongPtrW = get_style
    api.SetWindowLongPtrW = set_style
    api.GetDpiForWindow = bind(user32, 'GetDpiForWindow', U, H)
    api.GetSystemMetricsForDpi = bind(user32, 'GetSystemMetricsForDpi', ctypes.c_int, ctypes.c_int, U)
    api.GetSystemMenu = bind(user32, 'GetSystemMenu', wintypes.HMENU, H, wintypes.BOOL)
    api.EnableMenuItem = bind(user32, 'EnableMenuItem', wintypes.BOOL, wintypes.HMENU, U, U)
    api.SetMenuDefaultItem = bind(user32, 'SetMenuDefaultItem', wintypes.BOOL, wintypes.HMENU, U, U)
    api.TrackPopupMenu = bind(user32, 'TrackPopupMenu', wintypes.BOOL, wintypes.HMENU, U,
                              ctypes.c_int, ctypes.c_int, ctypes.c_int, H, ctypes.c_void_p)
    api.PostMessageW = bind(user32, 'PostMessageW', wintypes.BOOL, H, U, W, L)
    api.TrackMouseEvent = bind(user32, 'TrackMouseEvent', wintypes.BOOL, ctypes.POINTER(TRACKMOUSEEVENT))
    api.MonitorFromWindow = bind(user32, 'MonitorFromWindow', wintypes.HMONITOR, H, wintypes.DWORD)
    api.GetMonitorInfoW = bind(user32, 'GetMonitorInfoW', wintypes.BOOL, wintypes.HMONITOR, ctypes.POINTER(MONITORINFO))
    api.SHAppBarMessage = bind(shell32, 'SHAppBarMessage', ctypes.c_size_t, wintypes.DWORD, ctypes.POINTER(APPBARDATA))
    _api = api
    return api


GWL_STYLE = -16
WS_CAPTION = 0x00C00000
WS_THICKFRAME = 0x00040000
WS_SYSMENU = 0x00080000
WS_MINIMIZEBOX = 0x00020000
WS_MAXIMIZEBOX = 0x00010000
_NEEDED_STYLE = WS_CAPTION | WS_THICKFRAME | WS_SYSMENU | WS_MINIMIZEBOX | WS_MAXIMIZEBOX

SWP_NOSIZE, SWP_NOMOVE, SWP_NOZORDER = 0x0001, 0x0002, 0x0004
SWP_NOACTIVATE, SWP_FRAMECHANGED, SWP_NOOWNERZORDER = 0x0010, 0x0020, 0x0200
SM_CXSIZEFRAME, SM_CYSIZEFRAME, SM_CXPADDEDBORDER = 32, 33, 92
SC_SIZE, SC_MOVE, SC_MINIMIZE, SC_MAXIMIZE = 0xF000, 0xF010, 0xF020, 0xF030
SC_CLOSE, SC_RESTORE = 0xF060, 0xF120
MF_BYCOMMAND, MF_ENABLED, MF_GRAYED = 0x0, 0x0, 0x1
TPM_RIGHTBUTTON, TPM_RETURNCMD = 0x0002, 0x0100
TME_LEAVE, TME_NONCLIENT = 0x0002, 0x0010
MONITOR_DEFAULTTONEAREST = 2
ABM_GETSTATE, ABM_GETAUTOHIDEBAREX = 0x4, 0xB
ABS_AUTOHIDE = 0x1
_EDGES = (('left', 0), ('top', 1), ('right', 2), ('bottom', 3))


def frame_thickness(hwnd: int) -> int:
    """The sizing frame plus padding at *hwnd*'s DPI, in physical pixels."""
    api = _win32()
    dpi = api.GetDpiForWindow(hwnd) or 96
    return (api.GetSystemMetricsForDpi(SM_CYSIZEFRAME, dpi)
            + api.GetSystemMetricsForDpi(SM_CXPADDEDBORDER, dpi))


def autohide_edges(hwnd: int) -> tuple[str, ...]:
    """The edges of *hwnd*'s monitor that hold an auto-hide taskbar."""
    api = _win32()
    data = api.APPBARDATA()
    data.cbSize = api.ctypes.sizeof(data)
    if not api.SHAppBarMessage(ABM_GETSTATE, api.ctypes.byref(data)) & ABS_AUTOHIDE:
        return ()
    info = api.MONITORINFO()
    info.cbSize = api.ctypes.sizeof(info)
    monitor = api.MonitorFromWindow(hwnd, MONITOR_DEFAULTTONEAREST)
    if not monitor or not api.GetMonitorInfoW(monitor, api.ctypes.byref(info)):
        return ()
    found = []
    for name, edge in _EDGES:
        data = api.APPBARDATA()
        data.cbSize = api.ctypes.sizeof(data)
        data.uEdge = edge
        data.rc = info.rcMonitor
        if api.SHAppBarMessage(ABM_GETAUTOHIDEBAREX, api.ctypes.byref(data)):
            found.append(name)
    return tuple(found)


def _rect(rect) -> tuple[int, int, int, int]:
    return rect.left, rect.top, rect.right, rect.bottom


class _ChildHitFilter:
    """``HTTRANSPARENT`` for a native window inside the top-level wherever
    the top-level answers anything but ``HTCLIENT`` (made lazily, since it
    needs a QAbstractNativeEventFilter subclass)."""

    @staticmethod
    def make(chrome):
        from PySide6.QtCore import QAbstractNativeEventFilter

        class Filter(QAbstractNativeEventFilter):
            def nativeEventFilter(self, _event_type, message):
                answer = chrome._child_hit(message)
                return answer if answer is not None else (False, 0)

        return Filter()


class WindowsChrome:
    """The Windows side of FoamMesh's own title bar on *window*.

    Construct it before the window's first ``show()`` (it calls ``winId()``),
    store it where ``MainWindow.nativeEvent`` routes messages to
    :meth:`native_event`, then call :meth:`sync`, still before the first
    show: that is the call that removes the caption, keeping the client area
    where it was. Call :meth:`sync` again after the first show and after a
    theme, window-flag or DPI change.
    """

    def __init__(self, window, title_bar) -> None:
        self._window = window
        self._bar = title_bar
        self._active = sys.platform == 'win32'
        self._hwnd = 0
        self._hover = False
        self._pressed = False
        self._shown = None
        self._filter = None
        if not self._active:
            return
        self._hwnd = int(window.winId())
        try:
            title_bar.set_native_caption(True)
        except Exception:                                # noqa: BLE001
            logger.debug('the title bar refused the native caption', exc_info=True)
        try:
            title_bar.systemMenuRequested.connect(self.show_system_menu)
        except Exception:                                # noqa: BLE001
            logger.debug('no system-menu signal on the title bar', exc_info=True)
        self._ensure_style()
        self._update_child_filter()
        # No frame refresh here: until the caller has stored this object
        # where ``nativeEvent`` finds it, WM_NCCALCSIZE would not reach it.
        # The caller's first sync() (before the first show) does it.

    # -- the integrator's calls ---------------------------------------------

    @property
    def active(self) -> bool:
        return self._active

    def native_event(self, event_type, message):
        """``(True, result)`` for a message handled here, else ``None``.
        Cheap for the messages it does not handle; never raises."""
        if not self._active:
            return None
        try:
            msg = _win32().MSG.from_address(int(message))
            kind = msg.message
            if kind not in _HANDLED or (msg.hWnd or 0) != self._hwnd:
                return None
            if self._window.isFullScreen():
                return None
            if kind == WM_NCHITTEST:
                return True, self._hit(msg)
            if kind == WM_NCCALCSIZE:
                return self._calc_size(msg)
            if kind == WM_SYSCOMMAND:
                return self._sys_command(msg)
            return self._nc_mouse(kind, msg)
        except Exception:                                # noqa: BLE001
            logger.debug('window chrome: native event not handled', exc_info=True)
            return None

    def show_system_menu(self, global_pos) -> None:
        """The window's system menu at *global_pos* (Qt logical pixels)."""
        if not self._active:
            return
        try:
            x, y = self._physical_from_global(global_pos)
            self._track_menu(x, y)
        except Exception:                                # noqa: BLE001
            logger.debug('the system menu was not shown', exc_info=True)

    def sync(self) -> None:
        """Re-apply the styles, the border colour and the frame."""
        if not self._active:
            return
        try:
            self._ensure_style()
            self._apply_border()
            self._update_child_filter()
            self._refresh_frame(keep_client=True)
        except Exception:                                # noqa: BLE001
            logger.debug('window chrome: sync failed', exc_info=True)

    def remove(self) -> None:
        """Back to the native caption."""
        if not self._active:
            return
        self._active = False
        try:
            self._set_button(None)
            self._bar.systemMenuRequested.disconnect(self.show_system_menu)
        except Exception:                                # noqa: BLE001
            pass
        try:
            self._bar.set_native_caption(False)
        except Exception:                                # noqa: BLE001
            pass
        self._drop_child_filter()
        try:
            self._refresh_frame(keep_client=True)
        except Exception:                                # noqa: BLE001
            logger.debug('window chrome: frame refresh failed', exc_info=True)

    def normal_geometry(self):
        """The window's restored geometry (Qt logical pixels).

        ``QWidget.normalGeometry()`` is wrong while the window is maximised:
        Qt takes the restored window rectangle and subtracts the frame margins
        it measures *now*, and a maximised window's client starts the frame
        thickness below the window's top where a restored one starts at it.
        MEASURED at 100 %: the restored geometry read while maximised was
        8 px low and 8 px short. The difference is Qt's own top frame margin
        while maximised, so it is added back here.
        """
        normal = self._window.normalGeometry()
        if not self._active or not self._window.isMaximized():
            return normal
        try:
            top = self._window.windowHandle().frameMargins().top()
        except Exception:                                # noqa: BLE001
            return normal
        return normal.adjusted(0, -top, 0, 0) if top > 0 else normal

    def save_geometry(self):
        """``QWidget.saveGeometry()`` with the restored rectangle put right
        (see :meth:`normal_geometry`). Use it instead of ``saveGeometry``."""
        data = self._window.saveGeometry()
        if not self._active or not self._window.isMaximized():
            return data
        try:
            return patch_saved_normal(data, self.normal_geometry())
        except Exception:                                # noqa: BLE001
            return data

    # -- messages -------------------------------------------------------------

    def _bar_height(self, dpr: float) -> int:
        try:
            height = self._bar.height() or self._bar.HEIGHT
        except Exception:                                # noqa: BLE001
            height = 32
        return int(round(height * dpr))

    def _region_of(self, dpr: float):
        from PySide6.QtCore import QPointF

        def region(x: int, y: int) -> str:
            point = self._window.mapToGlobal(QPointF(x / dpr, y / dpr)).toPoint()
            return self._bar.region_at(point)
        return region

    def _hit_at(self, x: int, y: int, default: int) -> int:
        api = _win32()
        hwnd = self._hwnd
        window = api.RECT()
        api.GetWindowRect(hwnd, api.ctypes.byref(window))
        client = api.RECT()
        api.GetClientRect(hwnd, api.ctypes.byref(client))
        origin = api.POINT(0, 0)
        api.ClientToScreen(hwnd, api.ctypes.byref(origin))
        client_rect = (origin.x, origin.y, origin.x + client.right, origin.y + client.bottom)
        dpr = float(self._window.devicePixelRatioF() or 1.0)
        maximized = bool(api.IsZoomed(hwnd))
        strip = 0 if maximized else frame_thickness(hwnd)
        return hit_test(default=default, point=(x, y), window_rect=_rect(window),
                        client_rect=client_rect, maximized=maximized,
                        strip=strip, bar_height=self._bar_height(dpr),
                        region_of=self._region_of(dpr))

    def _hit(self, msg) -> int:
        api = _win32()
        default = api.DefWindowProcW(msg.hWnd, msg.message, msg.wParam, msg.lParam)
        x, y = lparam_point(msg.lParam)
        return self._hit_at(x, y, int(default))

    def _calc_size(self, msg):
        api = _win32()
        if not api.GetWindowLongPtrW(self._hwnd, GWL_STYLE) & WS_CAPTION:
            return None
        rect = api.RECT.from_address(msg.lParam)
        original = _rect(rect)
        api.DefWindowProcW(msg.hWnd, msg.message, msg.wParam, msg.lParam)
        maximized = bool(api.IsZoomed(self._hwnd))
        edges = autohide_edges(self._hwnd) if maximized else ()
        left, top, right, bottom = client_rect_for(
            original, _rect(rect), maximized=maximized,
            fallback_frame=frame_thickness(self._hwnd), autohide_edges=edges)
        rect.left, rect.top, rect.right, rect.bottom = left, top, right, bottom
        return True, 0

    def _sys_command(self, msg):
        """Erevnaa tab handover (2026-12-19): hosted by Erevnaa.AI in a tab,
        a minimise (system menu, keyboard) does nothing; every other system
        command goes on as before."""
        if (int(msg.wParam) & 0xFFF0) == SC_MINIMIZE and hosted_in_tab():
            return True, 0
        return None

    def _nc_mouse(self, kind: int, msg):
        hit = int(msg.wParam)
        if kind == WM_NCMOUSELEAVE:
            self._pressed = False
            self._set_button(None)
            return None
        if kind == WM_NCMOUSEMOVE:
            if hit == HTMAXBUTTON:
                if not self._hover:
                    self._track_leave()
                self._set_button('maximize')
            else:
                self._set_button(None)
            return None
        if kind in (WM_NCLBUTTONDOWN, WM_NCLBUTTONDBLCLK) and hit == HTMAXBUTTON:
            self._pressed = True
            self._set_button('maximize')
            return True, 0
        if kind == WM_NCLBUTTONUP and hit == HTMAXBUTTON:
            was_pressed = self._pressed
            self._pressed = False
            self._set_button('maximize')
            if was_pressed:
                self._bar.trigger('maximize')
            return True, 0
        if kind == WM_NCRBUTTONUP and hit in (HTCAPTION, HTSYSMENU):
            x, y = lparam_point(msg.lParam)
            self._track_menu(x, y)
            return True, 0
        return None

    def _set_button(self, button) -> None:
        if button is None:
            if not self._hover:
                return
            self._hover = False
            self._pressed = False
            self._shown = None
            self._bar.set_native_button_state(None, 'normal')
            return
        state = (button, 'pressed' if self._pressed else 'hover')
        if self._hover and state == self._shown:
            return                       # WM_NCMOUSEMOVE repeats; draw once
        self._hover = True
        self._shown = state
        self._bar.set_native_button_state(*state)

    def _track_leave(self) -> None:
        api = _win32()
        track = api.TRACKMOUSEEVENT()
        track.cbSize = api.ctypes.sizeof(track)
        track.dwFlags = TME_LEAVE | TME_NONCLIENT
        track.hwndTrack = self._hwnd
        api.TrackMouseEvent(api.ctypes.byref(track))

    # -- native title bar children -------------------------------------------

    def _child_hit(self, message):
        """The filter's answer for a WM_NCHITTEST sent to a native child."""
        if not self._active:
            return None
        try:
            api = _win32()
            msg = api.MSG.from_address(int(message))
            if msg.message != WM_NCHITTEST:
                return None
            hwnd = msg.hWnd or 0
            if hwnd == self._hwnd or not hwnd or not api.IsChild(self._hwnd, hwnd):
                return None
            if self._window.isFullScreen():
                return None
            x, y = lparam_point(msg.lParam)
            if self._hit_at(x, y, HTCLIENT) == HTCLIENT:
                return None
            return True, HTTRANSPARENT
        except Exception:                                # noqa: BLE001
            return None

    def _bar_is_native(self) -> bool:
        from PySide6.QtCore import Qt
        from PySide6.QtWidgets import QWidget

        bar = self._bar
        try:
            if bar.internalWinId():
                return True
            for child in bar.findChildren(QWidget):
                if child.internalWinId() and not child.isWindow():
                    return True
        except Exception:                                # noqa: BLE001
            return False
        return bool(bar.testAttribute(Qt.WidgetAttribute.WA_NativeWindow))

    def _update_child_filter(self) -> None:
        if self._bar_is_native():
            if self._filter is None:
                from PySide6.QtCore import QCoreApplication
                self._filter = _ChildHitFilter.make(self)
                QCoreApplication.instance().installNativeEventFilter(self._filter)
        else:
            self._drop_child_filter()

    def _drop_child_filter(self) -> None:
        if self._filter is None:
            return
        try:
            from PySide6.QtCore import QCoreApplication
            QCoreApplication.instance().removeNativeEventFilter(self._filter)
        except Exception:                                # noqa: BLE001
            pass
        self._filter = None

    # -- helpers ------------------------------------------------------------

    def _ensure_style(self) -> None:
        api = _win32()
        style = api.GetWindowLongPtrW(self._hwnd, GWL_STYLE)
        if self._window.isFullScreen() or (style & _NEEDED_STYLE) == _NEEDED_STYLE:
            return
        api.SetWindowLongPtrW(self._hwnd, GWL_STYLE, style | _NEEDED_STYLE)

    def _client_on_screen(self) -> tuple[int, int, int, int]:
        api = _win32()
        client = api.RECT()
        api.GetClientRect(self._hwnd, api.ctypes.byref(client))
        origin = api.POINT(0, 0)
        api.ClientToScreen(self._hwnd, api.ctypes.byref(origin))
        return origin.x, origin.y, origin.x + client.right, origin.y + client.bottom

    def _refresh_frame(self, keep_client: bool = False) -> None:
        """Make Windows ask ``WM_NCCALCSIZE`` again. With *keep_client* a
        restored window is then moved and sized so its client area is where
        it was: the caption's pixels are neither added to the client nor
        taken from it, and Qt's ``geometry()`` does not change."""
        api = _win32()
        flags = (SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE
                 | SWP_NOOWNERZORDER)
        restored = not (api.IsZoomed(self._hwnd) or api.IsIconic(self._hwnd)
                        or self._window.isFullScreen())
        before = self._client_on_screen() if keep_client and restored else None
        api.SetWindowPos(self._hwnd, None, 0, 0, 0, 0, flags | SWP_FRAMECHANGED)
        if before is None:
            return
        after = self._client_on_screen()
        if after == before:
            return
        window = api.RECT()
        api.GetWindowRect(self._hwnd, api.ctypes.byref(window))
        left = window.left + before[0] - after[0]
        top = window.top + before[1] - after[1]
        right = window.right + before[2] - after[2]
        bottom = window.bottom + before[3] - after[3]
        api.SetWindowPos(self._hwnd, None, left, top, right - left, bottom - top,
                         SWP_NOZORDER | SWP_NOACTIVATE | SWP_NOOWNERZORDER)

    def _apply_border(self) -> None:
        from foammesh.view.theming import window_frame
        try:
            from foammesh.app import app
            manager = getattr(app, 'themeManager', None)
            tokens = getattr(manager, 'tokens', None)
        except Exception:                                # noqa: BLE001
            return
        if tokens is None:
            return
        window_frame.apply_caption(
            self._window, dark=(manager.resolved_name == 'dark'),
            caption=tokens.value('background.chrome'),
            border=tokens.value('border.default'))

    def _physical_from_global(self, global_pos) -> tuple[int, int]:
        from PySide6.QtCore import QPointF
        api = _win32()
        local = self._window.mapFromGlobal(QPointF(global_pos))
        dpr = float(self._window.devicePixelRatioF() or 1.0)
        origin = api.POINT(0, 0)
        api.ClientToScreen(self._hwnd, api.ctypes.byref(origin))
        return (origin.x + int(round(local.x() * dpr)),
                origin.y + int(round(local.y() * dpr)))

    def _track_menu(self, x: int, y: int) -> None:
        api = _win32()
        hwnd = self._hwnd
        menu = api.GetSystemMenu(hwnd, False)
        if not menu:
            return
        maximized = bool(api.IsZoomed(hwnd))
        minimized = bool(api.IsIconic(hwnd))
        normal = not (maximized or minimized)

        def enable(command: int, on: bool) -> None:
            api.EnableMenuItem(menu, command, MF_BYCOMMAND | (MF_ENABLED if on else MF_GRAYED))

        enable(SC_RESTORE, not normal)
        enable(SC_MOVE, normal)
        enable(SC_SIZE, normal)
        # Erevnaa tab handover (2026-12-19): no minimise while hosted.
        enable(SC_MINIMIZE, not minimized and not hosted_in_tab())
        enable(SC_MAXIMIZE, not maximized)
        enable(SC_CLOSE, True)
        api.SetMenuDefaultItem(menu, SC_CLOSE, False)
        command = api.TrackPopupMenu(menu, TPM_RETURNCMD | TPM_RIGHTBUTTON,
                                     x, y, 0, hwnd, None)
        if command:
            api.PostMessageW(hwnd, WM_SYSCOMMAND, command, 0)
