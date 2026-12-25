"""Plan 35 CR6. The unreachable-runtime banner and the runtime diagnostics.

``WslHealthBar`` sits across the top of the window and is shown only while the
WSL health monitor says the runtime is ``unreachable``:

    The OpenFOAM runtime (OpenFOAM13Runtime) is not answering: <reason>.
    [Retry connection] [Restart WSL runtime] [Open diagnostics]

[Restart WSL runtime] runs ``wsl --terminate <distro>`` and probes again, but
only after the user has read that every job running in that distribution stops.

``RuntimeDiagnosticsDialog`` is the "OpenFOAM runtime diagnostics" window. It
is non-modal and opens at once; the profile the facade reports (a WSL round
trip, off the GUI thread) and the health monitor's recent history fill in when
they arrive. It is the one place ``wsl --shutdown`` is offered, behind a
warning that it stops every distribution on the machine.

Nothing here calls ``wsl.exe``: the monitor does, on a worker thread.
"""
from __future__ import annotations

import asyncio
import datetime
import logging
import posixpath
import time

import shiboken6
from PySide6.QtCore import QCoreApplication
from PySide6.QtGui import QFontDatabase
from PySide6.QtWidgets import (QDialog, QDialogButtonBox, QLabel, QPlainTextEdit,
                               QPushButton, QVBoxLayout)

from foammesh.core.jobs.wsl_health import UNREACHABLE
from foammesh.core.quantities import count_text
from foammesh.core.project.events import Event
from foammesh.view.main_window.recovery_offer import _Bar

logger = logging.getLogger(__name__)


async def confirm(parent, title: str, text: str) -> bool:
    """Ask before a destructive WSL action. Tests replace this."""
    from widgets.async_message_box import AsyncMessageBox
    return await AsyncMessageBox().confirm(parent, title, text)


def _clock(stamp, monitor=None) -> str:
    """A monitor time stamp as the local clock, ``HH:MM:SS``.

    DP-6613 (live capture 2026-12-04). The monitor stamps its probes with
    its own clock, ``time.monotonic()`` (seconds since the machine started),
    and this read them as wall-clock times: 13:16 on screen at 20:16. The
    stamp's age on the monitor's clock is taken off the wall clock now.
    """
    if not isinstance(stamp, (int, float)) or stamp <= 0:
        return 'never'
    try:
        return datetime.datetime.fromtimestamp(
            _wall_time(stamp, monitor)).strftime('%H:%M:%S')
    except (OverflowError, OSError, ValueError):
        return str(stamp)


def _wall_time(stamp: float, monitor=None) -> float:
    """The wall-clock (epoch) time of a monitor stamp."""
    clock = getattr(monitor, '_clock', None)
    if not callable(clock):
        clock = time.monotonic
    try:
        now = float(clock())
    except (TypeError, ValueError):
        now = time.monotonic()
    return time.time() - max(0.0, now - float(stamp))


def profile_lines(payload: dict | None) -> list[str]:
    """The selected runtime profile, as the diagnostics dialog always showed it."""
    payload = payload or {}
    selected = payload.get('selected_profile')
    if not selected:
        profiles = payload.get('profiles') or []
        reasons = [str(item.get('reason') or item.get('profile_id'))
                   for item in profiles]
        return reasons or ['No qualified runtime is available.']
    utilities = selected.get('utilities') or {}
    return [
        f"Profile: {selected.get('profile_id', '')}",
        f"Distribution: {selected.get('distribution', '')}",
        f"User: {selected.get('user', '')}",
        f"Bashrc: {selected.get('bashrc', '')}",
        f"Project: {selected.get('project', '')}",
        f"Version: {selected.get('version', '')}",
        f"Build: {selected.get('wm_options', '')}",
        f"MPI: {selected.get('mpi_identity', '')}",
        f"Fingerprint: {selected.get('fingerprint', '')}",
        '',
        *utility_lines(utilities),
    ]


#: DP-6613. How many utility names stand on one line.
UTILITY_COLUMNS = 3


def utility_lines(utilities: dict, columns: int = UTILITY_COLUMNS) -> list[str]:
    """The utilities by folder: the folder once, then the names in columns.

    DP-6613. The list repeated the same platform ``bin`` path on every line,
    so the names were lost in it. A utility found elsewhere gets its own
    folder heading; the text is shown in a fixed-width font, so the columns
    line up.
    """
    if not utilities:
        return ['Utilities: none found.']
    folders: dict[str, list[str]] = {}
    for name, path in sorted(utilities.items()):
        folder = posixpath.dirname(str(path or '')) or '(no path)'
        folders.setdefault(folder, []).append(str(name))
    lines = []
    for folder, names in sorted(folders.items(),
                                key=lambda item: (-len(item[1]), item[0])):
        lines.append(f'Utilities in {folder}:')
        width = max(len(name) for name in names) + 2
        for start in range(0, len(names), columns):
            row = names[start:start + columns]
            lines.append('  ' + ''.join(name.ljust(width)
                                        for name in row).rstrip())
    return lines


def profile_from_result(result) -> list[str]:
    """The profile lines for a facade answer, or the sentence that says why not."""
    if getattr(result, 'status', '') != 'accepted':
        return [str(getattr(result, 'message', '')
                    or QCoreApplication.translate(
                        'RuntimeDiagnosticsDialog',
                        'Runtime diagnostics failed.'))]
    return profile_lines(getattr(result, 'payload', None))


def diagnostics_text(result, monitor) -> str:
    """What the diagnostics window shows once the facade has answered
    (Plan 48 PA5: one text, for the window and for the local API)."""
    return '\n'.join([*profile_from_result(result), '',
                     *health_lines(monitor)])


def shutdown_question() -> str:
    """The sentence [Shut down WSL...] asks before it acts."""
    return QCoreApplication.translate(
        'RuntimeDiagnosticsDialog',
        'This runs "wsl --shutdown": every WSL distribution on this '
        'computer stops, including any job running in them and any '
        'other program using WSL. Continue?')


def health_lines(monitor) -> list[str]:
    """What the health monitor knows: state, last answer, recent changes."""
    if monitor is None:
        return ['WSL health: not watched (no WSL runtime is configured).']
    lines = [
        f'WSL health: {monitor.state}'
        + (f' ({monitor.reason})' if monitor.reason else ''),
        f'  Distribution: {monitor.distribution}',
        f'  Last probe: {_clock(monitor.last_probe_at, monitor)}',
        f'  Last answer: {_clock(monitor.last_alive_at, monitor)}',
    ]
    history = list(getattr(monitor, 'history', ()))[-8:]
    if history:
        lines.append('  Recent changes:')
        lines.extend(f'    {_clock(when, monitor)}  {state}' + (f'  {reason}' if reason else '')
                     for when, state, reason in history)
    return lines


class _Tasks:
    """Keeps the scheduled recovery coroutines alive until they finish."""

    def __init__(self):
        self.tasks: set[asyncio.Task] = set()

    def spawn(self, coroutine):
        try:
            task = asyncio.ensure_future(coroutine)
        except RuntimeError:        # no loop: nothing can be scheduled
            coroutine.close()
            return None
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return task

    def cancel(self):
        for task in tuple(self.tasks):
            task.cancel()
        self.tasks.clear()


class RuntimeDiagnosticsDialog(QDialog):
    """The runtime profile, the WSL health, and [Shut down WSL...]."""

    def __init__(self, health=None, parent=None):
        super().__init__(parent)
        self.setObjectName('runtimeDiagnosticsDialog')
        self.setWindowTitle(self.tr('OpenFOAM runtime diagnostics'))
        self.setModal(False)
        self._health = health
        self._tasks = _Tasks()
        self._profile = [self.tr('Asking the runtime…')]
        layout = QVBoxLayout(self)
        self.text = QPlainTextEdit(self)
        self.text.setObjectName('runtimeDiagnosticsText')
        self.text.setReadOnly(True)
        # DP-6613: the utility names stand in columns, so they need a
        # fixed-width font to line up.
        self.text.setFont(QFontDatabase.systemFont(
            QFontDatabase.SystemFont.FixedFont))
        layout.addWidget(self.text, 1)
        warning = QLabel(self.tr(
            'Shutting WSL down stops every WSL distribution on this computer, '
            'including any job running in them and any other program using WSL.'),
            self)
        warning.setWordWrap(True)
        layout.addWidget(warning)
        self.shutdownNote = QLabel(self.tr(
            'Shut down is not available: no WSL runtime is configured, so '
            'FoamMesh is not watching one.'), self)
        self.shutdownNote.setObjectName('wslShutdownNote')
        self.shutdownNote.setWordWrap(True)
        self.shutdownNote.setVisible(self._monitor() is None)
        layout.addWidget(self.shutdownNote)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, self)
        self.shutdownButton = QPushButton(self.tr('Shut down WSL…'), self)
        self.shutdownButton.setObjectName('wslShutdown')
        watched = self._monitor() is not None
        self.shutdownButton.setEnabled(watched)
        # DP-6613: a grey button says why it is grey.
        self.shutdownButton.setToolTip(self.tr(
            'Stops every WSL distribution on this computer. Asks first.')
            if watched else self.tr(
            'Not available: FoamMesh is not watching a WSL runtime here '
            '(none is configured), so there is nothing to shut down from '
            'this window.'))
        self.shutdownButton.clicked.connect(self._shutdownClicked)
        buttons.addButton(self.shutdownButton, QDialogButtonBox.ButtonRole.ActionRole)
        # DP-6613 (live capture 2026-12-04). QDialog makes the first
        # auto-default button its default when none is set, and that was
        # "Shut down WSL…": blue, and pressed by Enter. A destructive action
        # is never the default: Close is, and Shut down is never one.
        self.shutdownButton.setAutoDefault(False)
        self.shutdownButton.setDefault(False)
        self.closeButton = buttons.button(QDialogButtonBox.StandardButton.Close)
        self.closeButton.setAutoDefault(True)
        self.closeButton.setDefault(True)
        buttons.rejected.connect(self.close)
        layout.addWidget(buttons)
        self.resize(620, 460)
        self._render()

    def _monitor(self):
        return getattr(self._health, 'current', None) if self._health is not None else None

    def setProfile(self, result) -> None:
        self._profile = profile_from_result(result)
        self._render()

    def _render(self) -> None:
        if not shiboken6.isValid(self):
            return
        self.text.setPlainText('\n'.join(
            [*self._profile, '', *health_lines(self._monitor())]))

    def _shutdownClicked(self) -> None:
        self._tasks.spawn(self.shutdownWsl())

    async def shutdownWsl(self, confirmed: bool | None = None) -> str | None:
        """Shut WSL down. *confirmed* answers the question as its Yes would
        (the local API); left out, the person is asked (Plan 48 PA5)."""
        monitor = self._monitor()
        if monitor is None:
            return None
        if confirmed is None:
            confirmed = await confirm(self, self.tr('Shut down WSL'),
                                      shutdown_question())
        if not confirmed:
            return None
        self.shutdownButton.setEnabled(False)
        try:
            return await monitor.shutdown_all()
        finally:
            if shiboken6.isValid(self):
                self.shutdownButton.setEnabled(True)
                self._render()

    def closeEvent(self, event):
        self._tasks.cancel()
        super().closeEvent(event)


def show_runtime_diagnostics(parent, client, health=None) -> RuntimeDiagnosticsDialog:
    """Open the diagnostics window now and fill it when the facade answers."""
    from foammesh.view.facade_client import submit
    dialog = RuntimeDiagnosticsDialog(health, parent)
    dialog.show()
    dialog.raise_()

    def answered(result):
        if shiboken6.isValid(dialog):
            dialog.setProfile(result)
    if client is not None:
        dialog._submitted = submit(client, 'openfoam.runtime.diagnostics', {},
                                   then=answered)
    return dialog


class WslHealthBar(_Bar):
    """The runtime is not answering. [Retry] [Restart WSL runtime] [Diagnostics]."""

    def __init__(self, health, events=None, *, on_diagnostics=None, parent=None):
        super().__init__('wslHealthBar', parent)
        self.setAccessibleName(self.tr('OpenFOAM runtime not answering'))
        self._health = health
        self._tasks = _Tasks()
        self._onDiagnostics = on_diagnostics
        self.retryButton = self._button(
            self.tr('Retry connection'), 'wslRetryConnection', self._retryClicked)
        self.restartButton = self._button(
            self.tr('Restart WSL runtime'), 'wslRestartRuntime', self._restartClicked)
        self.diagnosticsButton = self._button(
            self.tr('Open diagnostics'), 'wslOpenDiagnostics', self._diagnosticsClicked)
        self._unsubscribe = None
        if events is not None:
            self._unsubscribe = events.subscribe(Event.WSL_HEALTH_CHANGED,
                                                 self._changed)
        monitor = self._monitor()
        self.setState(monitor.snapshot() if monitor is not None else {})

    def _monitor(self):
        return getattr(self._health, 'current', None)

    def _changed(self, event=None, **snapshot) -> None:
        if not shiboken6.isValid(self):
            return
        monitor = self._monitor()
        # Only the distribution the app uses puts the banner up.
        if monitor is not None and snapshot.get('distribution') not in (
                None, monitor.distribution):
            return
        self.setState(snapshot)

    def setState(self, snapshot: dict) -> None:
        state = snapshot.get('state')
        distribution = snapshot.get('distribution') or 'WSL'
        if snapshot.get('waiting_for_start'):
            # DP-6463. A run or Retry connection is waiting for a runtime
            # that may be starting: say so, rather than show nothing.
            self._text.setText(self.tr(
                'The OpenFOAM runtime ({0}) is slow to answer and may be '
                'starting. Waiting up to {1} s for it.').format(
                    distribution,
                    format(float(snapshot.get('start_wait_seconds') or 0), 'g')))
            self._busy(True)
            self.show()
            return
        if state != UNREACHABLE:
            self.hide()
            return
        reason = str(snapshot.get('reason') or '').rstrip('.')
        self._text.setText(self.tr(
            'The OpenFOAM runtime ({0}) is not answering{1}. Runs cannot start '
            'until it does.').format(distribution, f': {reason}' if reason else ''))
        self._busy(False)
        self.show()

    def _busy(self, busy: bool) -> None:
        for button in (self.retryButton, self.restartButton):
            button.setEnabled(not busy)

    def _retryClicked(self) -> None:
        self._tasks.spawn(self.retryConnection())

    def _restartClicked(self) -> None:
        self._tasks.spawn(self.restartRuntime())

    def _diagnosticsClicked(self) -> None:
        if self._onDiagnostics is not None:
            self._onDiagnostics()

    async def retryConnection(self) -> str | None:
        monitor = self._monitor()
        if monitor is None:
            return None
        self._busy(True)
        self._text.setText(self.tr('Asking the OpenFOAM runtime again…'))
        try:
            return await monitor.reconnect()
        finally:
            if shiboken6.isValid(self):
                self.setState(monitor.snapshot())

    def restartQuestion(self) -> str:
        """The sentence [Restart WSL runtime] asks before it acts."""
        monitor = self._monitor()
        running = monitor.jobs_running if monitor is not None else 0
        jobs = (self.tr(' {0} running there now and will stop.').format(
                    count_text(running, 'job is', 'jobs are'))
                if running else '')
        return self.tr(
            'This runs "wsl --terminate {0}". Every program in that '
            'distribution stops, including any mesher or checkMesh that is '
            'running.{1} Continue?').format(
                monitor.distribution if monitor is not None else '', jobs)

    def readout(self) -> dict:
        """The bar as it reads now (Plan 48 PA5)."""
        monitor = self._monitor()
        return {
            'shown': not self.isHidden(), 'text': self.text(),
            'state': dict(monitor.snapshot()) if monitor is not None else {},
            'retry': {'text': self.retryButton.text(),
                      'enabled': self.retryButton.isEnabled()},
            'restart': {'text': self.restartButton.text(),
                        'enabled': self.restartButton.isEnabled(),
                        'question': self.restartQuestion()},
            'diagnostics': {'text': self.diagnosticsButton.text(),
                            'enabled': self.diagnosticsButton.isEnabled()}}

    async def restartRuntime(self, confirmed: bool | None = None
                             ) -> str | None:
        """Restart the runtime. *confirmed* answers the question as its Yes
        would (the local API); left out, the person is asked (PA5)."""
        monitor = self._monitor()
        if monitor is None:
            return None
        if confirmed is None:
            confirmed = await confirm(
                self, self.tr('Restart WSL runtime'), self.restartQuestion())
        if not confirmed:
            return None
        self._busy(True)
        self._text.setText(self.tr('Restarting {0}…').format(monitor.distribution))
        try:
            return await monitor.restart_runtime()
        finally:
            if shiboken6.isValid(self):
                self.setState(monitor.snapshot())

    def leave(self) -> None:
        """Hear nothing more; touches no widget (the window may be gone)."""
        unsubscribe, self._unsubscribe = self._unsubscribe, None
        if unsubscribe is not None:
            unsubscribe()
        self._tasks.cancel()

    def dispose(self) -> None:
        self.leave()
        if shiboken6.isValid(self):
            self.hide()
            self.setParent(None)
            self.deleteLater()
