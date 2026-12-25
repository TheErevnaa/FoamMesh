#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Plan 35 CR1: the GUI thread says it is alive; a stall leaves its stacks.

A 250 ms ``QTimer`` on the GUI thread (:data:`TICK_MS`), on every tick:

* bumps the shared-memory heartbeat (``support.heartbeat``), which the crash
  helper reads from its own process -- ten seconds without a tick and it
  writes a hang dump, sixty and it offers to close (``support.crash_helper``);
* stamps the time of the tick for the stall monitor (below);
* measures the gap since the previous tick. A gap of :data:`STALL_SECONDS` or
  more is a stall that has just ended: it is logged with the last operation
  and :attr:`Watchdog.stalled` fires, which the status-bar item
  (:func:`attach_status_indicator`) turns into "UI was unresponsive for X s
  (details)", the details link opening ``watchdog.log``.

Every :data:`HELPER_CHECK_TICKS` ticks it also checks the crash helper is
still running, and logs once if it is not.

The stacks taken *while* the GUI thread is stuck come from two places, so
that neither walks a thread that is running Python (DP-988):

* a small monitor thread wakes every :data:`MONITOR_SECONDS`. When the GUI
  thread has not ticked for :data:`STALL_SECONDS` it writes every thread's
  stack in one call that holds the GIL, so the frames it reads cannot change
  under it, and keeps none of them (DP-8546). A GUI thread stuck in Python,
  or in a native call that released the GIL, is covered this way;
* on every wake the monitor also re-arms
  ``faulthandler.dump_traceback_later(STALL_SECONDS)`` into ``watchdog.log``.
  That timer runs in a C thread that needs no GIL, and it can only fire when
  the monitor could not take the GIL for :data:`STALL_SECONDS` -- that is,
  when some thread has held the GIL without running bytecode (a native call
  that holds it, like ``ctypes.PyDLL`` or a hung driver). Every other thread
  is then parked on the GIL, so the GIL-less walk reads frames that are not
  moving.

Before DP-988 the GUI tick armed faulthandler's timer itself, so the timer
also fired while the GUI thread was busy *in Python*, and its walk of a
changing frame chain crashed the process in python311.dll about half the
time (CR8's K8f child).

Plan 50 IP8 (DP-6405): ``watchdog.log`` rotates by size. Past
:data:`LOG_MAX_BYTES` it rolls over into ``watchdog.log.1`` .. ``.N``
(:data:`LOG_KEEP` kept). Only the monitor thread touches the file -- it
writes every line, rotates, and re-arms faulthandler on the new file -- and
the GUI thread hands it lines through a lock-free queue, so no lock is shared
with the GUI thread: a monitor stuck writing while the GUI thread is stalled
never makes the GUI thread wait, and a rotation never races a write.

Deviation from the plan's wording, deliberately: the stall *report* comes from
the tick that ends the stall, not from a separate Python thread. A Python
thread cannot run while the GUI thread holds the GIL -- the case that matters
most -- and the evidence taken *during* the stall already comes from threads
that need no GIL (faulthandler's, and the helper process).
"""
from __future__ import annotations

import collections
import datetime
import faulthandler
import logging
import os
import re
import sys
import tempfile
import threading
import time
import weakref
from pathlib import Path

from PySide6.QtCore import QObject, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QLabel

from foammesh.support import crash_helper, heartbeat

logger = logging.getLogger(__name__)

TICK_MS = 250
STALL_SECONDS = 2.0
HELPER_CHECK_TICKS = 40
MONITOR_SECONDS = 0.1
#: The frames kept of each end of a deep stack; faulthandler stops after 100,
#: without a word.
END_FRAMES = 50
#: DP-6405. ``watchdog.log`` rolls over past this size ...
LOG_MAX_BYTES = 2 * 1024 * 1024
#: ... and this many old files are kept (``watchdog.log.1`` is the newest).
LOG_KEEP = 3
#: A rotation the OS refused (the file open elsewhere) is retried after this.
ROTATE_RETRY_SECONDS = 60.0
#: DP-6407. The stalls kept in memory (newest last); the log keeps them all.
STALLS_KEPT = 200


def _now() -> str:
    return datetime.datetime.now().isoformat(timespec='milliseconds')


def _timeout_header(seconds: float) -> str:
    """faulthandler's own header, so one reader parses both kinds of dump."""
    whole = int(seconds)
    micro = int(round((seconds - whole) * 1_000_000))
    minutes, sec = divmod(whole, 60)
    hours, minutes = divmod(minutes, 60)
    text = f'Timeout ({hours}:{minutes:02d}:{sec:02d}'
    if micro:
        text += f'.{micro:06d}'
    return text + ')!'


_THREAD_LINE = re.compile(
    r'(?:Current thread|Thread) 0x([0-9a-fA-F]+)(?: \[.*\])? \(most recent call first\):')


def _outer_end(ident: int) -> list[str]:
    """The outermost frames of a very deep stack: what the user was doing.

    Only for a stack faulthandler cut short (100 frames). It does make frame
    objects, but lets go of the inner ones, where a widget may be in the
    middle of being made, as it walks out."""
    frame = sys._current_frames().get(ident)
    outer: collections.deque = collections.deque(maxlen=END_FRAMES)
    depth = 0
    while frame is not None:
        outer.append((frame.f_code, frame.f_lineno))
        frame = frame.f_back
        depth += 1
    omitted = max(0, depth - 2 * END_FRAMES)
    return [f'  ... ({omitted} frames omitted)'] + [
        f'  File "{code.co_filename}", line {line} in {code.co_name}'
        for code, line in outer]


def format_stacks(seconds: float, gui_ident: int | None,
                  skip_ident: int | None = None) -> str:
    """Every thread's stack, GUI thread first, in faulthandler's layout.

    DP-8546. Read by one C call that holds the GIL throughout and makes no
    frame objects. A frame object from ``sys._current_frames()`` keeps what
    its function holds until it is let go, and the GUI thread runs on
    meanwhile: with the GUI thread in an event filter called from inside a
    widget's constructor, that was PySide's stand-in for the half-made
    widget. It outlived the constructor, the finished widget lost its Python
    side, and deleting it later was an access violation in shiboken6.
    """
    names = {thread.ident: thread.name for thread in threading.enumerate()}
    with tempfile.TemporaryFile() as handle:
        faulthandler.dump_traceback(handle, all_threads=True)
        handle.seek(0)
        text = handle.read().decode('utf-8', 'replace')
    stacks: list = []
    for line in text.splitlines():
        head = _THREAD_LINE.match(line)
        if head:
            stacks.append((int(head.group(1), 16), []))
        elif stacks and line.strip():
            stacks[-1][1].append(line)
    stacks.sort(key=lambda stack: stack[0] != gui_ident)
    lines = [_timeout_header(seconds)]
    for ident, frames in stacks:
        if ident == skip_ident:
            continue
        if ident == gui_ident:
            label = ' (GUI thread)'
        else:
            label = f' ({names[ident]})' if names.get(ident) else ''
        # faulthandler's own header; '0x' is a hex prefix, not a times sign.
        lines.append('Thread 0x' + format(ident, '016x')
                     + f'{label} (most recent call first):')
        if len(frames) >= 2 * END_FRAMES:
            frames = frames[:END_FRAMES] + _outer_end(ident)
        lines.extend(frames)
        lines.append('')
    return '\n'.join(lines)


class Watchdog(QObject):
    """The GUI-thread heartbeat and stall recorder."""

    #: (seconds unresponsive, last operation)
    stalled = Signal(float, str)

    def __init__(self, log_path, parent=None, *, clock=time.monotonic,
                 stall_seconds: float = STALL_SECONDS):
        super().__init__(parent)
        self.log_path = Path(log_path)
        self._clock = clock
        self._stall_seconds = stall_seconds
        self._file = None
        self._last = None
        self._ticks = 0
        #: DP-6405. Lines for the monitor thread to write; ``deque.append``
        #: and ``popleft`` are atomic, so the GUI thread takes no lock.
        self._pending: collections.deque = collections.deque()
        self._rotate_retry_at = 0.0
        self._gui_ident: int | None = None
        self._beat_at: float | None = None     # real monotonic, for the monitor
        self._dumped_for: float | None = None  # the beat whose stall has stacks
        #: Plan 45 W1/V12: (beat, operation) read by the monitor while the
        #: GUI thread was stuck, so the report names what was running then
        #: rather than whatever the label reads once the stall is over.
        self._stall_op: tuple[float, str] | None = None
        self._monitor_stop = threading.Event()
        self._monitor: threading.Thread | None = None
        #: stall dumps the monitor wrote itself, holding the GIL
        self.python_dumps = 0
        self.stalls: list[tuple[float, str]] = []
        self._timer = QTimer(self)
        self._timer.setInterval(TICK_MS)
        self._timer.timeout.connect(self._tick)

    def start(self) -> None:
        if self._file is None:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            # Kept open: faulthandler writes to the descriptor from its own
            # thread and cannot open a file. Only the monitor thread writes
            # to it, rotates it and re-arms faulthandler on it (DP-6405).
            self._file = open(self.log_path, 'a', encoding='utf-8')
            self._write(f'--- watchdog for pid={os.getpid()} started {_now()} '
                        f'(stacks after {self._stall_seconds:.1f} s) ---')
        self._last = self._clock()
        self._gui_ident = threading.get_ident()
        self._beat_at = time.monotonic()
        heartbeat.beat()
        self._timer.start()
        if self._monitor is None:
            self._monitor_stop.clear()
            self._monitor = threading.Thread(
                target=self._run_monitor, name='foammesh-stall-monitor',
                daemon=True)
            self._monitor.start()

    def stop(self) -> None:
        self._timer.stop()
        monitor, self._monitor = self._monitor, None
        if monitor is not None:
            self._monitor_stop.set()
            monitor.join(timeout=2.0)
        try:
            faulthandler.cancel_dump_traceback_later()
        except Exception:                                  # noqa: BLE001
            pass
        if monitor is None or not monitor.is_alive():
            self._drain()           # the monitor has ended: nothing races it
        if self._file is not None:
            try:
                self._file.close()
            except OSError:
                pass
            self._file = None

    def _write(self, text: str) -> None:
        """Queue ``text`` for the monitor thread. Any thread; never blocks."""
        if self._file is None:
            return
        self._pending.append(text)

    def _drain(self) -> None:
        """Write the queued lines, rotating by size. Monitor thread only
        (or :meth:`stop`, once the monitor has ended)."""
        wrote = False
        while self._pending:
            handle = self._file
            if handle is None:
                self._pending.clear()
                return
            text = self._pending.popleft() + '\n'
            try:
                if (handle.tell() > 0
                        and handle.tell() + len(text) > LOG_MAX_BYTES
                        and time.monotonic() >= self._rotate_retry_at):
                    self._rotate()
                    handle = self._file
                    if handle is None:
                        return
                handle.write(text)
                wrote = True
            except (OSError, ValueError):
                pass
        if wrote and self._file is not None:
            try:
                self._file.flush()
            except (OSError, ValueError):
                pass

    def _rotate(self) -> None:
        """``watchdog.log`` -> ``.1`` -> ... -> ``.LOG_KEEP``; a fresh log.

        faulthandler holds the old descriptor, so its timer is cancelled
        before the file closes and re-armed on the new one. If the rename is
        refused (another process has the file open), the log is reopened and
        kept, and the next line tries again."""
        try:
            faulthandler.cancel_dump_traceback_later()
        except Exception:                                  # noqa: BLE001
            pass
        old, self._file = self._file, None
        try:
            if old is not None:
                old.flush()
                old.close()
        except (OSError, ValueError):
            pass
        try:
            base = str(self.log_path)
            oldest = Path(f'{base}.{LOG_KEEP}')
            if oldest.exists():
                oldest.unlink()
            for index in range(LOG_KEEP - 1, 0, -1):
                source = Path(f'{base}.{index}')
                if source.exists():
                    os.replace(source, f'{base}.{index + 1}')
            if LOG_KEEP > 0:
                os.replace(self.log_path, f'{base}.1')
            else:
                self.log_path.unlink()
            mode = 'w'
        except OSError as error:
            logger.debug('watchdog.log not rotated: %s', error)
            self._rotate_retry_at = time.monotonic() + ROTATE_RETRY_SECONDS
            mode = 'a'
        try:
            self._file = open(self.log_path, mode, encoding='utf-8')
        except OSError:
            self._file = None
            return
        self._arm()

    def _arm(self) -> None:
        """Re-arm the GIL-less dump; only the monitor thread calls this."""
        if self._file is None:
            return
        try:
            faulthandler.dump_traceback_later(
                self._stall_seconds, repeat=False, file=self._file,
                exit=False)
        except (OSError, ValueError, RuntimeError):
            pass

    def _run_monitor(self) -> None:
        own = threading.get_ident()
        armed_at = time.monotonic()
        self._drain()
        self._arm()
        while not self._monitor_stop.wait(MONITOR_SECONDS):
            self._drain()
            now = time.monotonic()
            beat = self._beat_at
            if now - armed_at >= self._stall_seconds:
                # This thread could not take the GIL for the whole timeout,
                # so faulthandler's timer has fired: the stall has stacks.
                self._dumped_for = beat
            self._arm()
            armed_at = now
            if (beat is not None and now - beat >= self._stall_seconds
                    and (self._stall_op is None or self._stall_op[0] != beat)):
                # Read while the GUI thread is still stuck: what it is
                # running now, not what the label says after it returns.
                self._stall_op = (beat, self._last_op())
            if (beat is None or self._dumped_for == beat
                    or now - beat < self._stall_seconds):
                continue
            self._dumped_for = beat
            try:
                text = format_stacks(self._stall_seconds, self._gui_ident,
                                     skip_ident=own)
            except Exception as error:                      # noqa: BLE001
                text = (f'{_timeout_header(self._stall_seconds)}\n'
                        f'(the stacks could not be read: {error!r})')
            self._write(text)
            self._drain()
            self.python_dumps += 1

    @staticmethod
    def _last_op() -> str:
        shared = heartbeat.block()
        if shared is None:
            return ''
        try:
            return heartbeat.read(shared)['last_op']
        except (ValueError, TypeError):
            return ''

    def _tick(self) -> None:
        now = self._clock()
        gap = now - self._last if self._last is not None else 0.0
        self._last = now
        stuck_beat = self._beat_at
        self._beat_at = time.monotonic()
        heartbeat.beat()
        self._ticks += 1
        if self._ticks % HELPER_CHECK_TICKS == 0:
            crash_helper.check_helper(logger)
        if gap >= self._stall_seconds:
            self._report(gap, stuck_beat)

    def _report(self, seconds: float, stuck_beat: float | None = None) -> None:
        seen = self._stall_op
        self._stall_op = None
        if seen is not None and stuck_beat is not None and seen[0] == stuck_beat:
            operation = seen[1]
        else:
            operation = self._last_op()
        self.stalls.append((seconds, operation))
        del self.stalls[:-STALLS_KEPT]
        self._write(f'[{_now()}] the GUI thread was unresponsive for '
                    f'{seconds:.1f} s; last operation: {operation or "none"}')
        logger.warning('The GUI thread was unresponsive for %.1f s (last '
                       'operation: %s); stacks in %s', seconds,
                       operation or 'none', self.log_path)
        self.stalled.emit(seconds, operation)


#: Plan 45 V12. How long the status-bar note stays once the GUI answers
#: again. The note reports a stall that is over; left up for good it read as
#: a standing fault ("UI was unresponsive for 15 s" minutes after a theme
#: switch). Every stall stays in ``watchdog.log``.
NOTE_SECONDS = 10.0


class StallIndicator(QLabel):
    """Status-bar item: "UI was unresponsive for X s (details)".

    Shown when a stall ends and cleared :data:`NOTE_SECONDS` later.
    """

    def __init__(self, log_path, parent=None, *, note_seconds: float = NOTE_SECONDS):
        super().__init__(parent)
        self._log_path = Path(log_path)
        self.setObjectName('uiStallIndicator')
        self.setTextFormat(Qt.TextFormat.RichText)
        self.linkActivated.connect(self._open)
        self._note_ms = int(note_seconds * 1000)
        self._shown = 0
        self.hide()

    def show_stall(self, seconds: float, operation: str = '') -> None:
        text = self.tr('UI was unresponsive for {0:.1f} s').format(seconds)
        self.setText(f'{text} (<a href="details">{self.tr("details")}</a>)')
        self.setToolTip(self.tr('Last operation: {0}\nStacks: {1}').format(
            operation or self.tr('none'), self._log_path))
        self.show()
        self._shown += 1
        shown, one = self._shown, weakref.ref(self)
        # Only the latest stall's note clears it: an earlier one's timer
        # finds a newer note up and leaves it.
        QTimer.singleShot(self._note_ms, self,
                          lambda: one() and shown == one()._shown
                          and one().hide())

    def _open(self, _link: str = '') -> None:
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(self._log_path)))


def attach_status_indicator(window, watchdog: Watchdog) -> StallIndicator | None:
    """Put the stall item in ``window``'s status bar; ``None`` without one."""
    status_bar = getattr(window, 'statusBar', None)
    if status_bar is None:
        return None
    bar = status_bar()
    if not hasattr(bar, 'addPermanentWidget'):
        return None
    indicator = StallIndicator(watchdog.log_path, bar)
    bar.addPermanentWidget(indicator)
    watchdog.stalled.connect(indicator.show_stall)
    return indicator


_state: dict = {'watchdog': None, 'indicator': None}


def start(log_path, window=None) -> Watchdog | None:
    """Start the process's watchdog (idempotent) and its status-bar item.

    ``None`` without a log path (the lifecycle log directory was not set up).
    """
    if log_path is None:
        return None
    watchdog = _state['watchdog']
    if watchdog is None:
        watchdog = Watchdog(log_path)
        _state['watchdog'] = watchdog
        watchdog.start()
    if window is not None and _state['indicator'] is None:
        _state['indicator'] = attach_status_indicator(window, watchdog)
    return watchdog


def stop() -> None:
    watchdog = _state['watchdog']
    _state['watchdog'] = None
    _state['indicator'] = None
    if watchdog is not None:
        watchdog.stop()
