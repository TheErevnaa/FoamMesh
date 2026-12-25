"""Plan 35 CR9. The unsaved-changes offer and the not-protected warning.

Two bars across the top of the window, both non-modal:

* ``RecoveryOfferBar`` -- a case opened with change sets the last session
  journalled but never saved. [Restore unsaved changes (K edits)] replays
  them as one undoable change set, [Open last saved] drops them, and
  [Show what changed] lists them without choosing either.
* ``ProtectionBar`` -- the autosave writer cannot reach the disk. It says so
  with the reason for as long as that is true ("Your changes are not being
  protected: the disk is full.") and offers [Save now] [Save as...]. The
  writer retries by itself; the bar goes when a retry succeeds.

``offer_recovery(window, autosave, ...)`` is the one entry point: it builds
whichever bars apply, puts them at the top of *layout*, and returns an
``AutosaveBars`` whose ``dispose()`` takes them down when the case closes.
Nothing here writes; the choices call back into ``Autosave``.
"""
from __future__ import annotations

import datetime
import logging
from typing import Callable

import shiboken6
from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtWidgets import (QDialog, QDialogButtonBox, QFrame, QHBoxLayout,
                               QLabel, QPlainTextEdit, QPushButton, QVBoxLayout)

from foammesh.core.facade.left_work import DISCARD, typed_offer
from foammesh.core.project import typed_file
from foammesh.core.quantities import count_text
from foammesh.view.theming.metrics import GAP, apply_bar_metrics

logger = logging.getLogger(__name__)


def _when(timestamp) -> str:
    if isinstance(timestamp, (int, float)):
        try:
            return datetime.datetime.fromtimestamp(timestamp).strftime('%H:%M:%S')
        except (OverflowError, OSError, ValueError):
            return ''
    return str(timestamp or '')


def describe_changes(entries: list[dict]) -> str:
    """The offered change sets, one per line, oldest first."""
    lines = []
    for entry in entries:
        action = entry.get('action') or entry.get('kind') or 'edit'
        when = _when(entry.get('timestamp'))
        head = f"{entry.get('seq')}. {action}" + (f'  ({when})' if when else '')
        lines.append(head)
        changes = entry.get('changes') or []
        for path in changes[:12]:
            lines.append(f'      {path}')
        if len(changes) > 12:
            lines.append(f'      ... and {len(changes) - 12} more')
    return '\n'.join(lines)


def changes_body(entries: list[dict], dropped: int = 0) -> str:
    """The text the changes window shows (Plan 48 PA5: one body, two readers)."""
    from PySide6.QtCore import QCoreApplication
    body = describe_changes(entries)
    if dropped:
        body += '\n\n' + QCoreApplication.translate(
            'ChangesDialog', '{0} damaged and cannot be restored.').format(
                count_text(dropped, 'further record was',
                           'further records were'))
    return body


class ChangesDialog(QDialog):
    """[Show what changed]: the list, non-modal, choosing nothing."""

    def __init__(self, entries: list[dict], dropped: int = 0, parent=None):
        super().__init__(parent)
        self.setObjectName('recoveryChangesDialog')
        self.setWindowTitle(self.tr('Unsaved changes'))
        self.setModal(False)
        layout = QVBoxLayout(self)
        intro = QLabel(self.tr(
            'These changes were made after the case was last saved and were '
            'kept when FoamMesh stopped unexpectedly.'), self)
        intro.setWordWrap(True)
        layout.addWidget(intro)
        self.text = QPlainTextEdit(self)
        self.text.setObjectName('recoveryChangesText')
        self.text.setReadOnly(True)
        self.text.setPlainText(changes_body(entries, dropped))
        layout.addWidget(self.text, 1)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, self)
        buttons.rejected.connect(self.close)
        layout.addWidget(buttons)
        self.resize(560, 360)


class _Bar(QFrame):
    def __init__(self, object_name: str, parent=None):
        super().__init__(parent)
        self.setObjectName(object_name)
        self.setFrameShape(QFrame.Shape.StyledPanel)
        self._layout = QHBoxLayout(self)
        apply_bar_metrics(self, self._layout)
        self._layout.setSpacing(GAP)
        self._text = QLabel(self)
        self._text.setWordWrap(True)
        self._text.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self._layout.addWidget(self._text, 1)

    def text(self) -> str:
        return self._text.text()

    def _button(self, text: str, object_name: str, slot) -> QPushButton:
        button = QPushButton(text, self)
        button.setObjectName(object_name)
        button.clicked.connect(slot)
        self._layout.addWidget(button)
        return button


class RecoveryOfferBar(_Bar):
    """[Restore unsaved changes (K edits)] [Open last saved] [Show what changed]."""

    restored = Signal(int, bool)     # how many, whether geometry came back
    discarded = Signal()

    def __init__(self, autosave, parent=None):
        super().__init__('recoveryOfferBar', parent)
        self.setAccessibleName(self.tr('Unsaved changes'))
        self._autosave = autosave
        self._dialog: ChangesDialog | None = None
        #: DP-7916. What a button did with the changes, None before that.
        self.answered: dict | None = None
        count = self._count()
        self._text.setText(self.tr(
            'FoamMesh stopped before this case was saved. {0} kept.').format(
                count_text(count, 'unsaved change was', 'unsaved changes were')))
        self.restoreButton = self._button(
            self.tr('Restore unsaved changes ({0})').format(
                count_text(count, 'edit')),
            'recoveryRestore', self._restore)
        self.discardButton = self._button(
            self.tr('Open last saved'), 'recoveryDiscard', self._discard)
        self.showButton = self._button(
            self.tr('Show what changed'), 'recoveryShow', self.showChanges)

    def _count(self) -> int:
        """The changes on offer, a value typed and not stored counted as
        one (DP-7949); 0 once a button was pressed."""
        if self.answered is not None:
            return 0
        offer = self._autosave.pending_recovery()
        return (offer.count if offer is not None else 0) + len(
            typed_file.entries(typed_offer(self._autosave)))

    def changesText(self) -> str:
        """What [Show what changed] lists, or '' once the offer is settled."""
        if not self._count():
            return ''
        offer = self._autosave.pending_recovery()
        typed = typed_file.lines(typed_offer(self._autosave))
        return '\n\n'.join(part for part in (
            changes_body(offer.describe(), offer.dropped_records)
            if offer is not None else '',
            '\n'.join([self.tr('Typed and not stored:'), *typed])
            if typed else '') if part)

    def readout(self) -> dict:
        """The bar as it reads now (Plan 48 PA5)."""
        offer = self._autosave.pending_recovery()
        return {
            'offered': bool(self._count()) and not self.isHidden(),
            'text': self.text(),
            'count': self._count(),
            'dropped': offer.dropped_records if offer is not None else 0,
            'restore': {'text': self.restoreButton.text(),
                        'enabled': self.restoreButton.isEnabled()},
            'discard': {'text': self.discardButton.text(),
                        'enabled': self.discardButton.isEnabled()},
            'show': {'text': self.showButton.text(),
                     'enabled': self.showButton.isEnabled()},
            'changes_text': self.changesText()}

    def showChanges(self) -> ChangesDialog | None:
        text = self.changesText()
        if not text:
            return None
        if self._dialog is None:
            self._dialog = ChangesDialog([], 0, self.window())
            self._dialog.text.setPlainText(text)
        self._dialog.show()
        self._dialog.raise_()
        return self._dialog

    def _restore(self) -> None:
        offer, count = self._autosave.pending_recovery(), self._count()
        if offer is None:
            if count:               # typed values only: the window puts them
                self.answered = {'state': 'recovered', 'changes': count}
            self._finish()
            if count:               # back on their pages (DP-7949)
                self.restored.emit(count, False)
            return
        if self._dialog is not None:
            self._dialog.close()
            self._dialog = None
        files = any(record.payload.get('files') for record in offer.records)
        try:
            self._autosave.restore()
        except Exception as error:  # noqa: BLE001 - say it; keep the offer
            logger.exception('restoring unsaved changes failed')
            self._text.setText(self.tr(
                'The unsaved changes could not be restored: {0}').format(error))
            return
        self.answered = {'state': 'recovered', 'changes': count}
        if offer.left_out:
            self._sayLeftOut(offer.left_out)
        else:
            self._finish()
        self.restored.emit(count, files)

    def _sayLeftOut(self, paths: list[str]) -> None:
        """DP-7231. Stay up to say which recovered values a later edit kept out."""
        self._text.setText(self.tr(
            'The unsaved changes were restored. {0} left out, because you '
            'changed the same setting after opening the case.').format(
                count_text(len(paths), 'recovered value was',
                           'recovered values were')))
        shown = paths[:20]
        if len(paths) > len(shown):
            shown = [*shown, '…']
        self._text.setToolTip('\n'.join(shown))
        self.restoreButton.hide()
        self.showButton.hide()
        self.discardButton.setText(self.tr('Close'))

    def _discard(self) -> None:
        count = self._count()
        if not count:
            self._finish()
            return
        self.answered = {'state': 'discarded', 'changes': count}
        try:
            self._autosave.discard_recovery()
            if typed_offer(self._autosave):
                self._autosave.typed.settle()
        except Exception:  # noqa: BLE001
            logger.exception('dropping unsaved changes failed')
        self._finish()
        self.discarded.emit()

    def answer(self, choice: str | None, note: dict | None = None):
        """DP-7877. Press the button of *choice* (recover, discard; None: the
        offer waits) and say what became of the changes, added to *note*, as
        ``left_work.answer`` does without a window."""
        offer, count = self._autosave.pending_recovery(), self._count()
        if not count:
            return note
        note = note or {}
        if choice == DISCARD:
            self._discard()
            return {**note, 'state': 'discarded', 'changes': count}
        if choice is not None:
            self._restore()
            if self._autosave.pending_recovery() is None:
                found = {**note, 'state': 'recovered',
                         'changes': count + note.get('changes', 0)}
                if offer is not None and offer.left_out:
                    found['left_out'] = list(offer.left_out)
                return found
            note = {**note, 'refusal': self.text()}
        return {**note, 'state': 'waiting', 'changes': count}

    def _finish(self) -> None:
        if self._dialog is not None:
            self._dialog.close()
            self._dialog = None
        self.hide()


class _StatusRelay(QObject):
    """Carries writer-thread status onto the GUI thread (queued)."""
    changed = Signal(bool, str)


class ProtectionBar(_Bar):
    """Your changes are not being protected: <reason>. [Save now] [Save as...]"""

    saveRequested = Signal()
    saveAsRequested = Signal()

    def __init__(self, autosave, parent=None):
        super().__init__('autosaveProtectionBar', parent)
        self.setAccessibleName(self.tr('Changes not protected'))
        self.saveButton = self._button(self.tr('Save now'), 'autosaveSaveNow',
                                       self.saveRequested.emit)
        self.saveAsButton = self._button(self.tr('Save as…'), 'autosaveSaveAs',
                                         self.saveAsRequested.emit)
        relay = self._relay = _StatusRelay(self)
        relay.changed.connect(self.setStatus)

        def _status(ok, reason):
            # The writer thread outlives a closed window; a bar that is gone
            # has nobody left to tell.
            if shiboken6.isValid(relay):
                relay.changed.emit(bool(ok), reason or '')
        self._remove = autosave.add_status_listener(_status)
        failure = autosave.failure
        self.setStatus(failure is None, failure or '')

    def readout(self) -> dict:
        """The bar as it reads now (Plan 48 PA5)."""
        return {'shown': not self.isHidden(), 'text': self.text(),
                'save_now': {'text': self.saveButton.text(),
                             'enabled': self.saveButton.isEnabled()},
                'save_as': {'text': self.saveAsButton.text(),
                            'enabled': self.saveAsButton.isEnabled()}}

    def setStatus(self, ok: bool, reason: str) -> None:
        if ok:
            self.hide()
            return
        self._text.setText(self.tr(
            'Your changes are not being protected: {0}.').format(reason.rstrip('.')))
        self.show()

    def detach(self) -> None:
        remove, self._remove = self._remove, None
        if remove is not None:
            remove()


class AutosaveBars:
    """What ``offer_recovery`` put up, and how to take it down."""

    def __init__(self, offer: RecoveryOfferBar | None, protection: ProtectionBar):
        self.offer = offer
        self.protection = protection

    def dispose(self) -> None:
        self.protection.detach()
        for bar in (self.offer, self.protection):
            if bar is None or not shiboken6.isValid(bar):
                continue
            if isinstance(bar, RecoveryOfferBar):
                bar._finish()
            bar.hide()
            bar.setParent(None)
            bar.deleteLater()
        self.offer = None


def offer_recovery(window, autosave, *, layout=None,
                   on_restored: Callable[[int, bool], None] | None = None,
                   on_save: Callable[[], None] | None = None,
                   on_save_as: Callable[[], None] | None = None,
                   ask_typed: bool = True) -> AutosaveBars | None:
    """Put up the recovery offer (if one is pending) and the protection bar.

    *layout* is a box layout the bars go at the top of; the window's central
    widget layout when it is not given. Returns ``None`` when there is no
    autosave to speak for. *ask_typed* False: the person has just said Yes, so
    typed values alone are no question any more (DP-7949).
    """
    if autosave is None:
        return None
    if layout is None:
        central = window.centralWidget() if hasattr(window, 'centralWidget') else None
        layout = central.layout() if central is not None else None
    parent = layout.parentWidget() if layout is not None else window
    protection = ProtectionBar(autosave, parent)
    if on_save is not None:
        protection.saveRequested.connect(on_save)
    if on_save_as is not None:
        protection.saveAsRequested.connect(on_save_as)
    offer = None
    if autosave.pending_recovery() is not None or (
            ask_typed and typed_offer(autosave)):
        offer = RecoveryOfferBar(autosave, parent)
        if on_restored is not None:
            offer.restored.connect(on_restored)
    if layout is not None:
        layout.insertWidget(0, protection)
        if offer is not None:
            layout.insertWidget(0, offer)
    return AutosaveBars(offer, protection)
