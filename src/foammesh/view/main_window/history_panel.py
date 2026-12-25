"""The History panel: every step Undo and Redo walk, and a jump to any of them.

Plan 40 UXD7 (F7d). Settings edits, geometry operations, finished steps and
mesh stage runs share one history, so this lists them in the order they happened ("Castellation run · 4,374
cells"), shows where the case stands now, and lets the user go to any step in
one move: the panel works out how many Undos or Redos lie between.
"""
from __future__ import annotations

from datetime import datetime, timezone

from qtpy.QtCore import Qt, Signal
from qtpy.QtGui import QFont
from qtpy.QtWidgets import (
    QHBoxLayout, QLabel, QListWidget, QListWidgetItem, QPushButton, QVBoxLayout,
    QWidget)

#: What each row means, kept on the item so a jump can be worked out.
_ROLE = Qt.ItemDataRole.UserRole


def local_clock(at) -> str:
    """``HH:MM:SS`` in local time for a history stamp (DP-6598).

    The stamps are written in UTC (``2026-12-04T16:13:00Z``). The list used
    to cut the clock out of the text, so it read 16:13 while the log under
    it, and the clock on the wall, read 20:13. A stamp with no offset is
    read as UTC, as the history writes it; one that cannot be read is shown
    as it was cut before.
    """
    text = str(at or '').strip()
    if not text:
        return ''
    try:
        moment = datetime.fromisoformat(text.replace('Z', '+00:00'))
    except ValueError:
        return text.replace('T', ' ')[11:19]
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone().strftime('%H:%M:%S')


class HistoryPanel(QWidget):
    """Rows, oldest first: the opened case, the steps taken, *Now*, the steps
    that were undone (still reachable with Redo)."""

    #: ``('undo' | 'redo', steps)``
    jumpRequested = Signal(str, int)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName('historyPanel')
        self._open = {}
        self._away = self._held = ''
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        self._hint = QLabel(self.tr(
            'Settings changes, geometry operations, finished steps and mesh '
            'stage runs, in the order they happened. Choose a step to return '
            'the case, and what it made, to it.'),
            self)
        self._hint.setObjectName('historyHint')
        self._hint.setWordWrap(True)
        outer.addWidget(self._hint)
        self._list = QListWidget(self)
        self._list.setObjectName('historyList')
        self._list.setAccessibleName(self.tr('History of steps'))
        self._list.itemDoubleClicked.connect(lambda _item: self._jump())
        self._list.currentItemChanged.connect(lambda *_: self._updateButton())
        outer.addWidget(self._list, 1)
        row = QHBoxLayout()
        row.addStretch(1)
        self._goTo = QPushButton(self.tr('Go to this step'), self)
        self._goTo.setObjectName('historyGoTo')
        self._goTo.clicked.connect(self._jump)
        row.addWidget(self._goTo)
        outer.addLayout(row)
        self.setEntries({'done': [], 'undone': []})

    # -- content ------------------------------------------------------------ #

    def setEntries(self, listing: dict, held: str = '') -> None:
        """Show ``{'done': [...], 'undone': [...]}`` from ``history.query``.

        DP-8182. *held* says why no step at all can be taken now, as while a
        run goes on; the listing says it of the steps a loaded mesh put away.
        """
        done = list(listing.get('done') or ())
        undone = list(listing.get('undone') or ())
        self._open = dict(listing.get('open') or {})
        self._away = self.tr(listing.get('away_reason') or '')
        self._held = held
        self._list.clear()
        self._add(self.tr('Before the first step'), ('undo', len(done)), '')
        for index, entry in enumerate(done):
            self._add(entry.get('label') or self.tr('Change'),
                      ('undo', len(done) - 1 - index), entry.get('at', ''),
                      unlock=bool(entry.get('unlock')),
                      kind=entry.get('kind') or ('stage' if entry.get('stage') else ''))
        now = self._add(self.tr('Now'), None, '', current=True)
        for index, entry in enumerate(undone):
            self._add(entry.get('label') or self.tr('Change'),
                      ('redo', index + 1), entry.get('at', ''),
                      unlock=bool(entry.get('unlock')),
                      kind=entry.get('kind') or ('stage' if entry.get('stage') else ''), undone=True)
        self._list.setCurrentItem(now)
        self._updateButton()

    def _add(self, text, move, at, *, kind='', undone=False, current=False,
             unlock=False):
        stamp = local_clock(at)
        item = QListWidgetItem(f'{stamp}  {text}' if stamp else text)
        item.setData(_ROLE, move)
        font = QFont(item.font())
        if current:
            font.setBold(True)
        if undone:
            font.setItalic(True)
        item.setFont(font)
        if unlock:                                              # DP-8596
            item.setToolTip(self.tr('Going back restores the mesh and the '
                                    'steps from before it'))
        elif kind == 'stage':
            item.setToolTip(self.tr('A mesh stage run: going back restores the '
                                    'mesh it replaced and that mesh’s task state'))
        elif kind == 'geometry':
            item.setToolTip(self.tr('A geometry operation: going back restores '
                                    'the geometry as it was before'))
        elif kind == 'task':
            item.setToolTip(self.tr('A finished step: going back reopens it and '
                                    'marks what came after as out of date'))
        if undone:
            item.setToolTip(self.tr('Undone. Going to it applies it again.'))
        if self._refusal(move):
            item.setToolTip(self._refusal(move))
        self._list.addItem(item)
        return item

    # -- moves --------------------------------------------------------------- #

    def rowMove(self, row: int):
        """``('undo' | 'redo', steps)`` to reach *row*, or ``None`` for Now."""
        item = self._list.item(row)
        return item.data(_ROLE) if item is not None else None

    def rowCount(self) -> int:
        return self._list.count()

    def rowText(self, row: int) -> str:
        return self._list.item(row).text()

    def selectRow(self, row: int) -> None:
        self._list.setCurrentRow(row)

    def _refusal(self, move) -> str:
        """DP-8182. Why *move* cannot be made now; '' when it can."""
        if not move or move[1] <= 0:
            return ''
        if self._held:
            return self._held
        return self._away if move[1] > self._open.get(move[0], move[1]) else ''

    def _chosen(self):
        """The move to the chosen row, or ``None`` when it is none."""
        item = self._list.currentItem()
        move = item.data(_ROLE) if item is not None else None
        return move if move and move[1] > 0 else None

    def _updateButton(self) -> None:
        move = self._chosen()
        refusal = self._refusal(move)
        self._goTo.setEnabled(move is not None and not refusal)
        self._goTo.setToolTip(refusal)

    def _jump(self) -> None:
        move = self._chosen()
        if move is not None and not self._refusal(move):
            self.jumpRequested.emit(move[0], int(move[1]))
