"""The CPU and RAM meters at the right end of the title bar (Plan 57 TB3).

One small widget draws both. What they measure is
:mod:`foammesh.support.resource_meter`'s: WSL or this computer, whichever the
meshers run in, never both. They read every two seconds on a worker thread,
and not at all while they are hidden or the window is minimised.

RAM turns amber by the rule FoamMesh refuses a load by, and red at 95 %.
The local API reads them through ``application.window.resource_usage``.
"""
from __future__ import annotations

import logging
import threading

from PySide6.QtCore import Property, QRect, QSize, Qt, QTimer
from PySide6.QtGui import QColor, QFontMetrics, QPainter
from PySide6.QtWidgets import QSizePolicy, QWidget

from foammesh.support.resource_meter import Reading, ResourceMeter
from foammesh.view.theming.metrics import GAP, GAP_SECTION

logger = logging.getLogger(__name__)

REFRESH_MS = 2000
#: How often a reading under way is asked for.
COLLECT_MS = 50
#: RAM at this share is drawn red.
RED_PERCENT = 95.0
BAR_WIDTH = 36
BAR_HEIGHT = 6
HEIGHT = 24
_WIDEST = '100 %'


def _gib(value: int) -> str:
    return '{0:.1f} GiB'.format(max(0, int(value)) / (1024 ** 3))


def _share(value: float | None) -> str:
    return '–' if value is None else '{0:.0f} %'.format(value)


class ResourceMeters(QWidget):
    """``meter`` is the seam for tests; ``gpu`` answers the video memory."""

    def __init__(self, parent: QWidget | None = None, *, meter=None, gpu=None):
        super().__init__(parent)
        self.setObjectName('resourceMeters')
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._meter = meter or ResourceMeter()
        self._gpu = gpu
        #: 0: figures and bars, 1: figures, 2: nothing (a narrow window).
        self._level = 0
        self._running = False
        self._reading: Reading | None = None
        self._box: list | None = None
        self.refreshes = 0
        self._track = QColor('#c9ced6')
        self._fill = QColor('#3b7dff')
        self._amber = QColor('#916100')
        self._red = QColor('#cf222e')
        self._text = QColor('#1b1f27')
        self._timer = QTimer(self)
        self._timer.setInterval(REFRESH_MS)
        self._timer.timeout.connect(self.refresh)
        self._collector = QTimer(self)
        self._collector.setInterval(COLLECT_MS)
        self._collector.timeout.connect(self._collect)
        self._describe()

    # -- colours the style sheet sets (qproperty-...) ------------------------ #

    def _colour(name):                                      # noqa: N805
        def get(self):
            return getattr(self, name)

        def put(self, colour):
            setattr(self, name, QColor(colour))
            self.update()
        return Property(QColor, get, put)

    trackColor = _colour('_track')
    fillColor = _colour('_fill')
    amberColor = _colour('_amber')
    redColor = _colour('_red')
    textColor = _colour('_text')
    del _colour

    # -- what it shows -------------------------------------------------------- #

    def reading(self) -> Reading | None:
        return self._reading

    def state(self) -> str:
        """The RAM meter's state: ``normal``, ``amber`` or ``red``."""
        held = self._reading
        if held is None:
            return 'normal'
        if held.ram is not None and held.ram >= RED_PERCENT:
            return 'red'
        return 'amber' if held.short else 'normal'

    def text(self) -> str:
        """The meters in words, as they read on the bar."""
        held = self._reading
        if held is not None and held.source == 'wsl_off':
            return self.tr('WSL off')
        cpu = held.cpu if held is not None else None
        ram = held.ram if held is not None else None
        return self.tr('CPU {0}  RAM {1}').format(_share(cpu), _share(ram))

    #: The levels a narrow window steps through.
    LEVELS = (0, 1, 2)

    def setLevel(self, level: int) -> None:
        """0: figures and bars. 1: the figures alone. 2: no room at all."""
        if level not in self.LEVELS:
            raise ValueError(f'unknown level: {level!r}')
        if level != self._level:
            self._level = level
            self.updateGeometry()
            self.update()

    def shownLevel(self) -> int:
        return self._level

    def setRunning(self, running: bool) -> None:
        """A mesher runs: WSL is then read from inside."""
        if bool(running) != self._running:
            self._running = bool(running)
            if self._timer.isActive():
                self.refresh()

    def readout(self) -> dict:
        held = self._reading
        answer = {'text': self.text(), 'level': self.state(),
                  'bars': self._level == 0, 'fits': self._level < 2, 'tooltip': self.toolTip(),
                  'reading': held.to_dict() if held is not None else None}
        gpu = self._gpu() if self._gpu is not None else None
        answer['video_memory'] = int(gpu) if gpu else None
        return answer

    def _describe(self) -> None:
        self.setAccessibleName(self.text())
        self.setToolTip(self._tooltip())

    def _tooltip(self) -> str:
        held = self._reading
        if held is None:
            return self.tr('Reading the processor and memory load…')
        if held.source == 'wsl_off':
            lines = [self.tr('WSL is not running. It starts with the next '
                             'mesh run.')]
        else:
            if held.source == 'computer':
                lines = [self.tr('This computer, where the meshers run')]
            elif held.inside:
                lines = [self.tr('WSL ({0}), read inside it while the mesher '
                                 'runs').format(held.distribution)]
            else:
                lines = [self.tr('WSL ({0}), read from Windows. Memory WSL '
                                 'has freed but not given back is counted.')
                         .format(held.distribution)]
            lines.append(self.tr('CPU: {0} of {1} cores').format(
                _share(held.cpu), held.cores))
            lines.append(self.tr('RAM: {0} of {1}').format(
                _gib(held.ram_used), _gib(held.ram_total)))
        lines.append(self.tr('FoamMesh itself: {0}').format(
            _gib(held.process)))
        lines.append(self.tr('Free on this computer: {0}').format(
            _gib(held.free)))
        gpu = self._gpu() if self._gpu is not None else None
        if gpu:
            lines.append(self.tr('Video memory: {0}').format(_gib(gpu)))
        if held.short:
            lines.append(self.tr('The free RAM is below what the next load '
                                 'needs.'))
        return '\n'.join(lines)

    # -- reading --------------------------------------------------------------- #

    def refresh(self) -> None:
        """Start one reading; it is shown when it is there."""
        window = self.window()
        if window is not None and window.isMinimized():
            self._meter.close()
            return
        if self._box is not None:                           # still under way
            return
        box: list = []
        self._box = box
        meter, running = self._meter, self._running

        def work():
            try:
                box.append(meter.read(running))
            except Exception:                               # noqa: BLE001
                logger.debug('Resource reading failed', exc_info=True)
                box.append(None)
        threading.Thread(target=work, name='foammesh-resource-meter',
                         daemon=True).start()
        self._collector.start()

    def _collect(self) -> None:
        box = self._box
        if box is not None and not box:
            return
        self._collector.stop()
        self._box = None
        if box and box[0] is not None:
            self.show_reading(box[0])

    def show_reading(self, reading: Reading) -> None:
        self.refreshes += 1
        self._reading = reading
        self._describe()
        self.update()

    def timerActive(self) -> bool:
        return self._timer.isActive()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._timer.start()
        self.refresh()

    def hideEvent(self, event) -> None:
        super().hideEvent(event)
        self._timer.stop()
        self._collector.stop()
        self._box = None
        self._meter.close()

    # -- size and drawing ------------------------------------------------------- #

    def _cell(self, bars: bool) -> tuple[int, int]:
        """``(label width, whole width)`` of one meter."""
        metrics = QFontMetrics(self.font())
        label = max(metrics.horizontalAdvance(name) for name in ('CPU', 'RAM'))
        bar = BAR_WIDTH + GAP if bars else 0
        return label, label + GAP + bar + metrics.horizontalAdvance(_WIDEST)

    def widthAt(self, level: int) -> int:
        if level == 2:
            return 0
        return 2 * self._cell(level == 0)[1] + GAP_SECTION

    def sizeHint(self) -> QSize:
        return QSize(self.widthAt(self._level), HEIGHT)

    minimumSizeHint = sizeHint

    def paintEvent(self, event) -> None:
        if self._level == 2:
            return
        with QPainter(self) as painter:
            painter.setFont(self.font())
            painter.setPen(self._text)
            middle = Qt.AlignmentFlag.AlignVCenter
            held = self._reading
            if held is not None and held.source == 'wsl_off':
                painter.drawText(self.rect(), middle | Qt.AlignmentFlag.AlignRight,
                                 self.text())
                return
            label, cell = self._cell(self._level == 0)
            height = self.height()
            ram = {'normal': None, 'amber': self._amber,
                   'red': self._red}[self.state()]
            for left, name, value, colour in (
                    (0, 'CPU', held.cpu if held else None, None),
                    (cell + GAP_SECTION, 'RAM', held.ram if held else None, ram)):
                painter.setPen(self._text)
                painter.drawText(QRect(left, 0, label, height), middle, name)
                x = left + label + GAP
                if self._level == 0:
                    track = QRect(x, (height - BAR_HEIGHT) // 2, BAR_WIDTH,
                                  BAR_HEIGHT)
                    painter.fillRect(track, self._track)
                    if value:
                        track.setWidth(max(1, round(BAR_WIDTH * value / 100.0)))
                        painter.fillRect(track, colour or self._fill)
                    x += BAR_WIDTH + GAP
                painter.setPen(colour or self._text)
                painter.drawText(QRect(x, 0, left + cell - x, height),
                                 middle | Qt.AlignmentFlag.AlignRight,
                                 _share(value))


class ResourceMetersMixin:
    """``application.window.resource_usage`` (``core/facade/plan48/
    resource_usage_routes.py``); ``self.window`` is the main window."""

    def resource_usage(self, shown=None) -> dict:
        """The meters as shown; *shown* ticks View > Show resource usage."""
        meters = self.window.resourceMeters()
        if meters is None:
            raise LookupError('this window does not show the CPU and RAM use')
        if shown is not None:
            self.window._resourceAction.setChecked(bool(shown))
        return {'shown': not meters.isHidden(), **meters.readout()}
