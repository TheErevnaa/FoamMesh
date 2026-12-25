"""The notification centre: a bell in the status bar (Plan 40 UXC5, F6d).

A sentence put on the status bar used to run the full width of the window and
vanish after a few seconds, so a warning that appeared while the user looked
elsewhere was simply lost. Now every timed status sentence is also kept as an
entry. The bell in the status bar counts the ones not yet seen; its popup lists
them newest first, each with a *Go to* that stands on the step the sentence was
about, and the sentence on the bar itself is cut to a readable length.

Modal boxes are untouched: they stay for decisions (overwrite, discard, quit).
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Callable, Optional

from PySide6.QtCore import QEvent, QObject, Qt, Signal
from PySide6.QtGui import QFontMetrics
from PySide6.QtWidgets import (
    QFrame, QHBoxLayout, QLabel, QProgressBar, QPushButton, QScrollArea,
    QSizePolicy, QStatusBar, QToolButton, QVBoxLayout, QWidget)
from foammesh.core import display_unit
from foammesh.view import closed_case
from foammesh.view.theming.metrics import GAP_TIGHT, MARGIN_TIGHT
from foammesh.view.theming.status_colors import set_bold_text
from foammesh.view.widgets.folded_note import FoldedNote

#: Longest sentence the bar itself shows, as a share of the window width.
BAR_SHARE = 0.55
#: Entries kept; the oldest go first.
MAX_ENTRIES = 200
#: Plan 44 MF3. The status strip is 24 px; the run bar in it is at most 160 px
#: wide and 4 px tall; the Notifications chip is no taller than 18 px.
STATUS_HEIGHT = 24
RUN_BAR_WIDTH = 160
RUN_BAR_HEIGHT = 4
CHIP_HEIGHT = 18

_WARNING_WORDS = (
    'warning', 'cannot', "can't", 'could not', "couldn't", 'failed', 'fail',
    'refused', 'not ', 'no ', 'unavailable', 'error', 'missing', 'skipped',
    'stopped', 'cancelled', 'canceled', 'lost', 'unable')


#: DP-6605. The space between two notices, and above and below a row's text.
ROW_GAP = GAP_TIGHT
ROW_PAD = 2

_SENTENCE_END = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9\"'(])")


def _one_line(text) -> str:
    """*text* with every run of blanks as one; ``File\u00a0→\u00a0Save`` keeps
    the blanks that hold it together."""
    return re.sub(r'[ \t\r\n]+', ' ', str(text or '')).strip()


def first_sentence(text: str) -> str:
    """DP-6605. The first sentence of *text* (all of it when it is one)."""
    flat = _one_line(text)
    parts = _SENTENCE_END.split(flat, maxsplit=1)
    return parts[0] if parts else flat


#: DP-6605 (live 2026-12-04). Where a long word (a folder path) may wrap.
_BREAK_AFTER = re.compile(r'([\\/_.,;:=-])(?=\S)')
_ZWSP = '\u200b'
#: The width of the notification popup: its rows fit it, nothing scrolls
#: sideways.
PANEL_WIDTH = 460


def breakable(text: str) -> str:
    """*text* with an invisible break after each path separator, so a folder
    path wraps inside the row instead of widening it."""
    return _BREAK_AFTER.sub(r'\1' + _ZWSP, str(text or ''))


class NoticeLine(FoldedNote):
    """DP-6605. A notification's text: its first sentence on one line, the
    whole text when opened. ``text()`` is the whole row text (the local
    API's ``shown``); a resize or a fold says so, so the row's More button
    shows exactly while something is off screen.

    Live 2026-12-04: the rows were 482 px in a 432 px viewport (a word
    wrapped label is as wide as its longest word, and a folder path is one
    word), and an opened row stayed 28 px tall, cutting its second line. The
    line now takes the width the row gives it (a path breaks at its
    separators) and, opened, holds the height of its wrapped text.
    """

    reflowed = Signal()

    def __init__(self, parent=None) -> None:
        self._whole = ''
        super().__init__(parent)
        policy = self.sizePolicy()
        policy.setHorizontalPolicy(QSizePolicy.Policy.Ignored)
        self.setSizePolicy(policy)
        self.foldChanged.connect(lambda _opened: self._holdHeight())

    def setText(self, text: str) -> None:                  # noqa: N802
        self._whole = str(text or '')
        super().setText(breakable(self._whole))

    def text(self) -> str:                                  # noqa: D401
        """The whole row text, as it was given (no break marks)."""
        return self._whole

    def _holdHeight(self) -> None:
        """Opened, the line asks for the height of its wrapped text, so the
        row (and the list under the scroll area) grows with it."""
        wanted = (self.heightForWidth(self.width())
                  if self.isOpen() and self.width() > 0 else 0)
        if self.minimumHeight() != wanted:
            self.setMinimumHeight(max(wanted, 0))

    def resizeEvent(self, event) -> None:                   # noqa: N802
        super().resizeEvent(event)
        self._holdHeight()
        self.reflowed.emit()


def classify(text: str) -> str:
    """``'warning'`` for a sentence that reports a problem, else ``'info'``."""
    low = text.lower()
    return 'warning' if any(word in low for word in _WARNING_WORDS) else 'info'


@dataclass
class Notification:
    text: str
    severity: str
    when: float
    #: What *Go to* stands on: a workflow step, and a branch route token.
    target: Optional[tuple] = None
    count: int = 1
    seen: bool = False
    id: int = field(default=0)


class NotificationLog(QObject):
    """The entries, newest last. Pure model: no widgets."""

    changed = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._entries: list[Notification] = []
        self._next = 1

    def entries(self) -> list[Notification]:
        return list(self._entries)

    def unseen(self) -> int:
        return sum(1 for entry in self._entries if not entry.seen)

    def post(self, text: str, target=None) -> Notification | None:
        text = _one_line(text)
        if not text:
            return None
        last = self._entries[-1] if self._entries else None
        if last is not None and last.text == text and last.target == target:
            last.count += 1
            last.when = time.time()
            last.seen = False
            entry = last
        else:
            entry = Notification(text, classify(text), time.time(), target,
                                 id=self._next)
            self._next += 1
            self._entries.append(entry)
            del self._entries[:-MAX_ENTRIES]
        self.changed.emit()
        return entry

    def markSeen(self) -> None:
        if self.unseen():
            for entry in self._entries:
                entry.seen = True
            self.changed.emit()

    def clear(self) -> None:
        if self._entries:
            self._entries.clear()
            self.changed.emit()


class NotificationPanel(QFrame):
    """The popup under the bell."""

    def __init__(self, log: NotificationLog, goTo: Callable, parent=None):
        super().__init__(parent, Qt.WindowType.Popup)
        self.setObjectName('notificationPanel')
        self.setFrameShape(QFrame.Shape.StyledPanel)
        self._log = log
        self._goTo = goTo
        outer = QVBoxLayout(self)
        head = QHBoxLayout()
        title = QLabel(self.tr('Notifications'))
        set_bold_text(title)
        head.addWidget(title, 1)
        self.clearButton = QPushButton(self.tr('Clear all'))
        self.clearButton.setObjectName('notificationClear')
        self.clearButton.clicked.connect(log.clear)
        head.addWidget(self.clearButton)
        outer.addLayout(head)
        self._rows = QVBoxLayout()
        # DP-6605: about 4 px between notices, not a blank line.
        self._rows.setSpacing(GAP_TIGHT)
        holder = QWidget()
        holder.setLayout(self._rows)
        scroll = QScrollArea()
        scroll.setObjectName('notificationScroll')
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        # DP-6605 (live): the rows fit the width; nothing scrolls sideways.
        scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setWidget(holder)
        self._scroll = scroll
        outer.addWidget(scroll, 1)
        self.setMinimumSize(PANEL_WIDTH, 260)
        self.setMaximumWidth(PANEL_WIDTH)
        log.changed.connect(self.rebuild)
        self.rebuild()

    def rebuild(self) -> None:
        #: Dialog review 2026-12-04: each row's text and More button, by
        #: notification id, for the local API's fold state (``rowFold``).
        self._folds = {}
        while self._rows.count():
            item = self._rows.takeAt(0)
            if item.widget() is not None:
                item.widget().deleteLater()
        entries = self._log.entries()
        if not entries:
            empty = QLabel(self.emptyText())
            empty.setObjectName('notificationEmpty')
            self._rows.addWidget(empty)
        for entry in reversed(entries):
            self._rows.addWidget(self._row(entry))
        self._rows.addStretch(1)
        self.clearButton.setEnabled(bool(entries))

    def _row(self, entry: Notification) -> QWidget:
        row = QWidget()
        row.setObjectName('notificationRow')
        row.setProperty('severity', entry.severity)
        layout = QHBoxLayout(row)
        # DP-6605. A long notice (the GPU paragraph) filled the popup in bold
        # and pushed every other entry out of view, and the short ones stood
        # a blank line apart. Each notice is now its first sentence in normal
        # weight, with More to read the rest, and rows sit 4 px apart.
        layout.setContentsMargins(MARGIN_TIGHT, ROW_PAD, MARGIN_TIGHT, ROW_PAD)
        layout.setSpacing(GAP_TIGHT)
        label = NoticeLine(row)
        label.setObjectName('notificationText')
        label.setTextFormat(Qt.TextFormat.PlainText)
        label.setText(self.rowText(entry))
        label.setSummary(self.summaryText(entry))
        label.setAccessibleName(self.rowText(entry))
        label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(label, 1, Qt.AlignmentFlag.AlignTop)
        more = QPushButton(self.tr('More'), row)
        more.setObjectName('notificationMore')
        more.setFlat(True)
        more.setCursor(Qt.CursorShape.PointingHandCursor)
        more.clicked.connect(label.toggle)

        def follow(*_args, note=label, button=more):
            opened = note.isOpen()
            button.setText(self.tr('Less') if opened else self.tr('More'))
            button.setVisible(opened or note.holdsMore())

        label.foldChanged.connect(follow)
        label.reflowed.connect(follow)
        follow()
        layout.addWidget(more, 0, Qt.AlignmentFlag.AlignTop)
        self.__dict__.setdefault('_folds', {})[entry.id] = (label, more)
        button = QPushButton(self.tr('Go to'))
        button.setObjectName('notificationGoTo')
        button.setEnabled(entry.target is not None)
        button.clicked.connect(lambda _=False, e=entry: self._go(e))
        layout.addWidget(button, 0, Qt.AlignmentFlag.AlignTop)
        return row

    def _go(self, entry: Notification) -> None:
        self.hide()
        self._goTo(entry)

    @staticmethod
    def rowText(entry: Notification) -> str:
        """The words a row shows: the time, the sentence, the repeat count."""
        stamp = time.strftime('%H:%M:%S', time.localtime(entry.when))
        text = entry.text + (f'  (x{entry.count})' if entry.count > 1 else '')
        return f'{stamp}  {text}'

    @staticmethod
    def summaryText(entry: Notification) -> str:
        """DP-6605. The one line a folded row shows: the time and the
        first sentence (with the repeat count)."""
        stamp = time.strftime('%H:%M:%S', time.localtime(entry.when))
        text = first_sentence(entry.text) + (
            f'  (x{entry.count})' if entry.count > 1 else '')
        return f'{stamp}  {text}'

    def emptyText(self) -> str:
        """What the panel says when there is nothing in it."""
        return self.tr('Nothing to report.')

    def _fold(self, entry_id: int):
        found = self.__dict__.get('_folds', {}).get(int(entry_id))
        if found is None:
            raise ValueError(f'there is no notification {entry_id}')
        return found

    def rowFold(self, entry_id: int) -> dict:
        """Dialog review 2026-12-04. The row's fold as shown: whether the
        whole text is open, whether its More/Less button shows, the button's
        word and the one line the folded row shows."""
        note, more = self._fold(entry_id)
        return {'open': note.isOpen(), 'more_shown': not more.isHidden(),
                'more_text': more.text(), 'summary': note.summary()}

    def pressMore(self, entry_id: int, opened=None) -> dict:
        """Press the row's More (or Less) button, as a click does; with
        ``opened`` given, only when the row is not already so."""
        note, more = self._fold(entry_id)
        if more.isHidden():
            raise ValueError('that notification shows all of its text; it '
                             'has no More to press')
        if opened is None or bool(opened) != note.isOpen():
            more.click()
        return self.rowFold(entry_id)

    def goTo(self, entry_id: int) -> None:
        """Press the *Go to* of the row for entry ``entry_id``."""
        entry = next((e for e in self._log.entries()
                      if e.id == int(entry_id)), None)
        if entry is None:
            raise ValueError(f'there is no notification {entry_id}')
        if entry.target is None:
            raise ValueError('that notification has nowhere to go to')
        self._go(entry)


class StatusRunBar(QProgressBar):
    """Plan 44 MF3 (U7). The compact bar of the run host in the status strip.

    The run and progress strip used to stand between the menu and the view;
    the bar, the stage text and the Cancel now live in the status strip, to
    the right of its message. The stage text and the Cancel are the widgets
    they always were (``JobProgressWidget`` for a mesher run,
    ``LocalTaskStatus`` for a load, an export or a measurement); this bar
    stands in front of them and shows exactly while any of them does. A job
    reports no fraction, so it is the busy kind."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName('statusRunBar')
        self.setRange(0, 0)
        self.setTextVisible(False)
        self.setFixedHeight(RUN_BAR_HEIGHT)
        self.setMaximumWidth(RUN_BAR_WIDTH)
        self.setMinimumWidth(RUN_BAR_WIDTH // 2)
        self.setAccessibleName(self.tr('Run progress'))
        self._watched: list = []
        self.hide()

    def watch(self, widget: QWidget) -> None:
        """Show this bar while *widget* (a run host) is shown."""
        if widget in self._watched:
            return
        self._watched.append(widget)
        widget.installEventFilter(self)
        self.sync()

    def sync(self) -> None:
        busy = any(not w.isHidden() for w in self._watched)
        if busy != (not self.isHidden()):
            self.setVisible(busy)

    def eventFilter(self, watched, event):
        if event.type() in (QEvent.Type.Show, QEvent.Type.Hide,
                            QEvent.Type.ShowToParent,
                            QEvent.Type.HideToParent):
            self.sync()
        return False


def say_outcome(bar, text: str, timeout: int) -> None:
    """Say how a run ended; it stays until something else is worth saying.

    DP-8352. "snap was cancelled." stood for under a second, and then the
    packing of the mesh file was said over it for good.
    """
    bar.showMessage(text, timeout)
    keep = getattr(bar, 'keepOutcome', None)
    if callable(keep):
        keep(text)


def say_routine(bar, text: str, timeout: int = 0) -> None:
    """Say what goes on by itself, not over how a run ended (DP-8352)."""
    routine = getattr(bar, 'showRoutine', None)
    (routine if callable(routine) else bar.showMessage)(text, timeout)


def drop_outcome(bar) -> None:
    """A new run, or the case is closed: that line is about neither."""
    drop = getattr(bar, 'dropOutcome', None)
    if callable(drop):
        drop()


class NotifyStatusBar(QStatusBar):
    """A status bar that keeps what it is told, and shows it short."""

    def __init__(self, window, targetProvider: Callable, goTo: Callable):
        super().__init__(window)
        self._window = window
        self._permanent: list = []
        #: DP-8352. How the last run ended, while that is what stands here.
        self._outcome = ''
        #: DP-8663. The last message as it is shown, and the whole of it.
        self._cut = ('', '')
        self.messageChanged.connect(self._tipWhole)
        self.messageChanged.connect(self._outcomeBack)
        self._targetProvider = targetProvider
        self.log = NotificationLog(self)
        self.panel = NotificationPanel(self.log, goTo, window)
        self.panel.hide()
        # Plan 44 MF3: a 24 px strip (a top line is drawn by the style sheet).
        self.setFixedHeight(STATUS_HEIGHT)
        self.runBar = StatusRunBar()
        self.addPermanentWidget(self.runBar)
        self.bell = QToolButton()
        self.bell.setObjectName('notificationBell')
        self.bell.setAutoRaise(True)
        # The chip is drawn by the style sheet (1 px border, 10 px of side
        # padding, 3 px radius); it is never taller than 18 px.
        self.bell.setMaximumHeight(CHIP_HEIGHT)
        self.bell.setToolTip(self.tr('Notifications'))
        self.bell.setAccessibleName(self.tr('Notifications'))
        self.bell.clicked.connect(self.showPanel)
        self.addPermanentWidget(self.bell)
        self.log.changed.connect(self._refreshBell)
        self._refreshBell()

    def addPermanentWidget(self, widget, stretch: int = 0) -> None:  # noqa: N802
        """Run hosts (the job progress, a load's mirror) stand left of the
        Notifications chip, which stays the last item; each one also drives
        the run bar."""
        bell = getattr(self, 'bell', None)
        if bell is None or widget is bell:
            self._permanent.append(widget)
            super().addPermanentWidget(widget, stretch)
            return
        index = len(self._permanent) - 1
        self._permanent.insert(index, widget)
        self.insertPermanentWidget(index, widget, stretch)
        self.runBar.watch(widget)

    def _refreshBell(self) -> None:
        unseen = self.log.unseen()
        self.bell.setText(
            self.tr('Notifications') if not unseen
            else self.tr('Notifications ({0})').format(unseen))
        self.bell.setProperty('unseen', unseen)

    def showPanel(self) -> None:
        panel = self.panel
        anchor = self.bell.mapToGlobal(self.bell.rect().topRight())
        panel.adjustSize()
        panel.move(anchor.x() - panel.width(), anchor.y() - panel.height())
        panel.show()
        self.log.markSeen()

    def showMessage(self, text, timeout: int = 0) -> None:  # noqa: N802
        if closed_case.silenced(text):                      # DP-8104
            return
        self._outcome = ''
        text = display_unit.in_text(text)
        if timeout and timeout > 0:
            try:
                target = self._targetProvider()
            except Exception:
                target = None
            self.log.post(text, target)
        line = self.shortened(text)
        self._cut = (line, _one_line(text))
        super().showMessage(line, timeout)
        self._tipWhole(self.currentMessage())

    def _tipWhole(self, shown: str) -> None:
        """DP-8663. The tip has all of a message that ends in dots here."""
        line, whole = self._cut
        self.setToolTip(whole if shown == line != whole else '')

    def keepOutcome(self, text: str) -> None:
        """Keep *text*, which was just said, with no time of its own."""
        line = self.shortened(display_unit.in_text(text))
        if line and self.currentMessage() == line:
            self._outcome = line
            super().showMessage(line)

    def showRoutine(self, text: str, timeout: int = 0) -> None:
        if not self._outcome:
            self.showMessage(text, timeout)
        elif timeout > 0 and not closed_case.silenced(text):
            self.log.post(display_unit.in_text(text), None)

    def dropOutcome(self) -> None:
        if self._outcome:
            self.clearMessage()

    def clearMessage(self) -> None:  # noqa: N802
        self._outcome = ''
        super().clearMessage()

    def _outcomeBack(self, shown: str) -> None:
        """The tip of a menu entry stood over it and is gone."""
        if not shown and self._outcome:
            super().showMessage(self._outcome)

    def shortened(self, text: str) -> str:
        width = int(max(self._window.width(), 600) * BAR_SHARE)
        flat = _one_line(text)
        return QFontMetrics(self.font()).elidedText(
            flat, Qt.TextElideMode.ElideRight, width)


def install_notification_centre(window, targetProvider, goTo) -> NotifyStatusBar:
    """Swap the designed status bar for the one with a bell.

    ``targetProvider()`` answers where the user is standing (whatever
    ``goTo(entry)`` can return to); both are the window's, not this module's.
    """
    bar = NotifyStatusBar(window, targetProvider, goTo)
    window.setStatusBar(bar)
    window._ui.statusbar = bar
    return bar
