"""What the last run did, said inline instead of in a modal (Plan 30 WP-08).

F-09/F-22. A finished mesh run raised ``QMessageBox.information`` -- "Run
gmsh-2026-09-05 completed." -- over the viewport that was at that moment
drawing the mesh it was talking about. The user had to dismiss the sentence to
see the thing the sentence was about, and the run id it named appears nowhere
else in the interface. A preview of a pending edit was announced the same way.

This is the replacement: one line under the step page, in the bottom bar,
carrying the same words without taking the window away. It also carries the
Cancel for a run that is still going, because the surface that says a run is
happening is the surface a user looks at to stop it.
"""
from __future__ import annotations

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QPushButton

from foammesh.core import display_unit
from foammesh.view.theming.metrics import GAP, apply_bar_metrics

from .run_narration import log_label


#: D06-S3. WSL normally answers within a second or two.
WAIT_SAID_AFTER = 5.0


class RunStatusStrip(QFrame):
    """Running / finished / failed, in one line, never modal."""

    #: The user asked to stop whatever is running.
    cancelRequested = Signal()
    #: The user took up the offer the strip was showing -- CP-02: a run that
    #: produced no mesh clears the viewport, and the previous accepted result
    #: is put back only when the user asks for it, by name.
    offerAccepted = Signal()
    #: The user asked to see the log of the run this line is about. Carries
    #: the path, because the strip does not know how this build opens files.
    logRequested = Signal(str)

    def __init__(self, parent=None, *, docked: bool = False):
        super().__init__(parent)
        #: VI12 (F6c). A docked strip is the copy that sits under the page
        #: footer. It shows only while a run is going, so the Cancel is where
        #: the user is looking; the Run details strip keeps the sentence.
        self._docked = bool(docked)
        self._mirrors = []
        self.setObjectName('runDockStrip' if docked else 'runStatusStrip')
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setAccessibleName(self.tr('Run status'))
        self._state = 'idle'
        #: DP-9245. A Cancel is wanted / the footer's Cancel is on screen.
        self._cancelWanted = False
        self._cancelElsewhere = False
        #: D06-S3. What a run waits for: ``() -> (name, seconds) | None``;
        #: and the run's own sentence while the wait is said in its place.
        self._waitSource = None
        self._saidBeforeWait = None
        self._waitClock = QTimer(self)
        self._waitClock.setInterval(1000)
        self._waitClock.timeout.connect(self._sayWait)

        layout = QHBoxLayout(self)
        # DP-191. The shell's bars share one inset, measured from the
        # bar's own edge, so their content starts at one x.
        apply_bar_metrics(self, layout)
        layout.setSpacing(GAP)
        self._text = QLabel(self)
        self._text.setObjectName(
            'runDockText' if docked else 'runStatusText')
        self._text.setWordWrap(True)
        self._text.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse)
        self._cancel = QPushButton(self.tr('Cancel'), self)
        self._cancel.setObjectName(
            'runDockCancel' if docked else 'runStatusCancel')
        # DP-186. The name a screen reader announces has to contain the
        # words painted on the button, or voice control cannot reach it:
        # `click Cancel` matched nothing while the name read `Stop the
        # running job`. The button's own text is its name; what it does
        # is a description, which is where the rest of the app puts it.
        self._cancel.setAccessibleDescription(
            self.tr('Stop the running job.'))
        self._cancel.clicked.connect(self._onCancel)
        self._offer = QPushButton(self)
        self._offer.setObjectName(
            'runDockOffer' if docked else 'runStatusOffer')
        self._offer.clicked.connect(self._onOffer)
        # Plan 31 CP-07 item 6. The log path was in the run payload and on no
        # surface: a user whose parallel run failed was left to find it under
        # the case directory, which is where the processor* directories are --
        # the internals this work package exists to stop making them read.
        self._log = QPushButton(self.tr('Show log'), self)
        self._log.setObjectName(
            'runDockLog' if docked else 'runStatusLog')
        self._log.setAccessibleDescription(
            self.tr('Open the log of this run.'))
        self._log.setFlat(True)
        self._log.clicked.connect(self._onLog)
        self._logPath = ''
        layout.addWidget(self._text, 1)
        layout.addWidget(self._offer)
        layout.addWidget(self._log)
        layout.addWidget(self._cancel)
        self.clear()

    # -- state ------------------------------------------------------------- #

    def addMirror(self, other: 'RunStatusStrip') -> None:
        """Keep ``other`` saying what this strip says (VI12).

        The mirror's buttons act through this strip, so there is one Cancel,
        one offer and one log whichever copy the user presses.
        """
        self._mirrors.append(other)
        other.cancelRequested.connect(self._onCancel)
        other.offerAccepted.connect(self._onOffer)
        other.logRequested.connect(self.logRequested)
        other._copyFrom(self)

    def _copyFrom(self, source: 'RunStatusStrip') -> None:
        self._state = source._state
        self._render(source._text.text(), '')
        self._text.setProperty(
            'foammeshStatus', source._text.property('foammeshStatus'))
        self._cancelElsewhere = source._cancelElsewhere
        self._showCancel(source._cancelWanted
                         and source._state in ('running', 'cancelling'))
        self._cancel.setEnabled(source._cancel.isEnabled())
        self._cancel.setText(source._cancel.text())
        self._offer.setVisible(False)
        self._setLog(source._logPath)
        self._applyDock()

    def setCancelElsewhere(self, elsewhere: bool) -> None:
        """DP-9245. One Cancel by a run: the footer's, while it is shown."""
        self._cancelElsewhere = bool(elsewhere)
        self._showCancel(self._cancelWanted)
        self._forward('setCancelElsewhere', elsewhere)

    def _showCancel(self, wanted: bool) -> None:
        self._cancelWanted = bool(wanted)
        self._cancel.setVisible(self._cancelWanted
                                and not self._cancelElsewhere)

    def _applyDock(self) -> None:
        if self._docked:
            self.setVisible(self._state in ('running', 'cancelling'))

    def _forward(self, name: str, *args, **kwargs) -> None:
        for mirror in self._mirrors:
            getattr(mirror, name)(*args, **kwargs)

    @property
    def state(self) -> str:
        return self._state

    def text(self) -> str:
        return self._text.text()

    def cancelVisible(self) -> bool:
        return self._cancel.isVisible()

    def offerVisible(self) -> bool:
        return self._offer.isVisible()

    def offerText(self) -> str:
        return self._offer.text()

    def logVisible(self) -> bool:
        return self._log.isVisible()

    def logPath(self) -> str:
        return self._logPath

    def setWaitSource(self, source) -> None:
        """D06-S3. ``source()`` answers ``(distribution, seconds)`` while no
        program of the run has answered, ``None`` once one has."""
        self._waitSource = source

    def _sayWait(self) -> None:
        if self._state != 'running' or self._waitSource is None:
            self._waitClock.stop()
            return
        waiting = self._waitSource()
        if waiting is None or waiting[1] < WAIT_SAID_AFTER:
            if self._saidBeforeWait is not None:
                said, self._saidBeforeWait = self._saidBeforeWait, None
                self._say(said)
            return
        if self._saidBeforeWait is None:
            self._saidBeforeWait = self.text()
        self._say(self.tr('Waiting for WSL ({0}), {1} s').format(
            waiting[0], int(waiting[1])))

    def _say(self, text: str) -> None:
        self._render(text, '')
        self._forward('_say', text)

    def clear(self) -> None:
        self._state = 'idle'
        self._render('', '')
        self._showCancel(False)
        self._offer.setVisible(False)
        self._setLog('')
        self.hide()
        self._forward('clear')

    def showRunning(self, message: str, *, cancelable: bool = True,
                    log: str = '') -> None:
        """A run is under way. Cancel belongs here while it is."""
        self._state = 'running'
        self._render(message, '')
        self._cancel.setEnabled(True)
        self._cancel.setText(self.tr('Cancel'))
        self._showCancel(cancelable)
        self._offer.setVisible(False)
        self._setLog(log)
        self._applyDock()
        if not self._docked:
            self.show()
        self._forward('showRunning', message, cancelable=cancelable, log=log)
        self._saidBeforeWait = None
        if self._waitSource is not None:
            self._waitClock.start()
            self._sayWait()

    def showResult(self, message: str, *, failed: bool = False,
                   log: str = '') -> None:
        """A run finished. The verdict is text; the mesh is already drawn."""
        self._state = 'failed' if failed else 'finished'
        self._render(message, 'error' if failed else '')
        self._showCancel(False)
        self._offer.setVisible(False)
        self._setLog(log)
        if self._docked:
            self._applyDock()
        else:
            self.setVisible(bool(message))
        self._forward('showResult', message, failed=failed, log=log)

    def showOffer(self, message: str, action: str, *,
                  failed: bool = True, log: str = '') -> None:
        """Say what happened, and put one named alternative next to it.

        CP-02. A run that produced no mesh clears the viewport -- leaving the
        previous mesh up under this run's verdict is the F-37 defect. But an
        empty viewport is not the whole truth either when the case still holds
        an earlier accepted mesh, so that mesh is offered here by name, and
        drawn only if the user picks it. Never silently, and never as the
        failed run's own result.
        """
        self._state = 'offer'
        self._render(message, 'error' if failed else '')
        self._showCancel(False)
        self._offer.setText(action)
        self._offer.setAccessibleName(action)
        self._offer.setVisible(bool(action))
        # DP-133. An offer is not always a failure now -- a run that finished
        # can offer its surface pass -- and a finished run's log has to
        # survive the offer replacing the result line. Defaults to '', which
        # is what the CP-02 caller passed by hand.
        self._setLog(log)
        if self._docked:
            self._applyDock()
        else:
            self.setVisible(bool(message))
        self._forward('showOffer', message, action, failed=failed, log=log)

    def addNote(self, note: str) -> None:
        """DP-8077. Add a sentence to the line that is there; its state, its
        offer and its log stay."""
        text = self.text()
        note = display_unit.in_text(note)
        if not note or note in text:
            return
        between = '' if not text else ' ' if text.endswith('.') else ' · '
        self._render(f'{text}{between}{note}',
                     self._text.property('foammeshStatus') or '')
        if not self._docked:
            self.show()
        self._forward('addNote', note)

    def markCancelling(self) -> None:
        self._state = 'cancelling'
        self._cancel.setEnabled(False)
        self._cancel.setText(self.tr('Cancelling…'))
        self._applyDock()
        self._forward('markCancelling')

    # -- internals --------------------------------------------------------- #

    def _onCancel(self) -> None:
        self.markCancelling()
        self.cancelRequested.emit()

    def _onOffer(self) -> None:
        self._offer.setVisible(False)
        self.offerAccepted.emit()

    def _onLog(self) -> None:
        if self._logPath:
            self.logRequested.emit(self._logPath)

    def _setLog(self, log: str) -> None:
        """Offer the log only when there is one, and name the file on it.

        A permanently visible `Show log` that does nothing half the time is
        worse than no button: it teaches the user the product is broken.
        """
        self._logPath = str(log or '')
        self._log.setText(self.tr(log_label(self._logPath)))
        self._log.setVisible(bool(self._logPath))

    def _render(self, message: str, role: str) -> None:
        message = display_unit.in_text(message)
        self._text.setText(message)
        self._text.setAccessibleName(message)
        # Colour is reinforcement only: the sentence carries the meaning, and
        # `foammeshStatus` keeps the shade inside the theme tokens.
        if self._text.property('foammeshStatus') != role:
            self._text.setProperty('foammeshStatus', role)
            style = self._text.style()
            if style is not None:
                style.unpolish(self._text)
                style.polish(self._text)
