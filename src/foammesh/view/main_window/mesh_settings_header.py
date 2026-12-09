"""Plan 54 W1: the header at the right-hand end of the step bar.

Two controls (plan section 4.4, glossary "Header"):

* ``meshSettingsRoute``: the text ``OpenFOAM · snappyHexMesh · Medium``;
  a press opens the Mesh settings sheet (Change mesher… is on it).
* ``meshSettingsCores``: ``2 cores ▾``; a press drops down the mode
  (``meshSettingsMode``) and the cores (``meshSettingsCoreCount``) and
  changes them with no sheet. The values are this machine's (app settings,
  R0 decision 3) and apply to the next run; cores above what the machine
  has are lowered, and one status line says so. Its tooltip is
  ``Auto: N cores…``.

The local API reaches both through ``window.mesh_settings`` and
``window.mesh_resources`` (``core/facade/plan48/w1_routes.py``).
"""
from __future__ import annotations

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QComboBox, QFormLayout, QHBoxLayout, QMenu, QToolButton, QWidget,
    QWidgetAction)

from foammesh.view.meshing_method import resources as machine
from foammesh.view.widgets.limited_inputs import LimitedNumber
from foammesh.view.theming.metrics import GAP_TIGHT

ARROW = '▾'
DOT = ' · '


class MeshSettingsHeader(QWidget):
    """The route text and the cores control, side by side."""

    #: The route text was pressed: open the Mesh settings sheet.
    settingsRequested = Signal()
    #: Mode or cores changed: ``{'mode', 'cores'}``.
    resourcesChanged = Signal(dict)
    #: One status line (a lowered core count).
    statusMessage = Signal(str)

    def __init__(self, parent=None, *, settings=None):
        super().__init__(parent)
        self.setObjectName('meshSettingsHeader')
        self._settings = settings
        self._engine = ''
        self._target = ''
        self._size = ''
        self._running = False
        self._changedWhileRunning = False
        self._syncing = False

        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(GAP_TIGHT)

        self._route = QToolButton(self)
        self._route.setObjectName('meshSettingsRoute')
        self._route.setAutoRaise(True)
        self._route.setAccessibleName(self.tr('Mesh settings'))
        self._route.setToolTip(self.tr(
            'Target, mesher, mesh size and physics preset. Press to open '
            'Mesh settings; Change mesher… is there.'))
        self._route.clicked.connect(
            lambda _checked=False: self.settingsRequested.emit())
        layout.addWidget(self._route)

        self._cores = QToolButton(self)
        self._cores.setObjectName('meshSettingsCores')
        self._cores.setAutoRaise(True)
        self._cores.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self._cores.setAccessibleName(self.tr('Cores'))
        menu = QMenu(self._cores)
        menu.setObjectName('meshSettingsCoresMenu')
        body = QWidget(menu)
        form = QFormLayout(body)
        self._mode = QComboBox(body)
        self._mode.setObjectName('meshSettingsMode')
        self._mode.setAccessibleName(self.tr('Mode'))
        for key in machine.MODES:
            self._mode.addItem(self.tr(machine.MODE_TITLES[key]), key)
        form.addRow(self.tr('Mode'), self._mode)
        self._count = LimitedNumber(
            body, minimum=1, maximum=float(machine.machine_cores()),
            value=1, decimals=0, step=1)
        self._count.setObjectName('meshSettingsCoreCount')
        self._count.setAccessibleName(self.tr('Cores'))
        form.addRow(self.tr('Cores'), self._count)
        action = QWidgetAction(menu)
        action.setDefaultWidget(body)
        menu.addAction(action)
        self._cores.setMenu(menu)
        layout.addWidget(self._cores)

        self._mode.currentIndexChanged.connect(self._onEdited)
        self._count.valueChanged.connect(self._onEdited)

    # -- what it shows ----------------------------------------------------- #

    def setRoute(self, target: str, engine_id: str, size: str = '') -> None:
        """``target`` and ``engine_id`` are ids (``openfoam``, ``snappy``);
        ``size`` the mesh size level (``medium``)."""
        self._target = str(target or '')
        self._engine = str(engine_id or '')
        self._size = str(size or '')
        self._showRoute()
        self._showCores()

    def routeText(self) -> str:
        return self._route.text()

    def _showRoute(self) -> None:
        from foammesh.core.case import route as case_route
        parts = []
        if self._target:
            parts.append(case_route.target_name(self._target))
        if self._engine:
            parts.append(case_route.display_name(self._engine))
        if self._size:
            parts.append(self._size.capitalize())
        self._route.setText(DOT.join(parts) or self.tr('Mesh settings'))
        self._route.setVisible(bool(parts))

    def resources(self) -> machine.Resources:
        return machine.current(self._settings)

    def coresText(self) -> str:
        return self._cores.text()

    def coresTooltip(self) -> str:
        return self._cores.toolTip()

    def _showCores(self) -> None:
        held = self.resources()
        self._syncing = True
        try:
            index = self._mode.findData(held.mode)
            self._mode.setCurrentIndex(max(index, 0))
            shown = machine.count(held, self._engine or 'snappy')
            self._count.setValue(float(min(shown, self._count.maximum())))
            self._count.setEnabled(held.mode == 'parallel')
        finally:
            self._syncing = False
        text = machine.header_text(
            held, self._engine or 'snappy',
            next_run=self._running and self._changedWhileRunning)
        self._cores.setText(f'{text} {ARROW}')
        self._cores.setToolTip(machine.tooltip(held, self._engine or 'snappy'))

    # -- a change ---------------------------------------------------------- #

    def _onEdited(self, *_):
        if self._syncing:
            return
        mode = self._mode.currentData() or 'auto'
        cores = int(self._count.value()) if mode == 'parallel' else 0
        self.setResources(mode, cores)

    def setResources(self, mode: str, cores: int = 0) -> dict:
        """Choose mode and cores as the drop-down does; returns what holds.

        Cores above the machine's are lowered with one status line. The
        value is this machine's and applies to the next run.
        """
        wanted = str(getattr(mode, 'value', mode)).rsplit('.', 1)[-1]
        if wanted.lower() not in machine.MODES:
            raise ValueError('mode is auto, serial or parallel')
        mode = machine.normal_mode(mode)
        try:
            cores = max(0, int(cores or 0))
        except (TypeError, ValueError):
            raise ValueError('cores is a whole number') from None
        if mode != 'parallel':
            cores = 0
        elif cores < 1:
            raise ValueError('a parallel run needs at least one core')
        wanted, note = machine.lowered(machine.Resources(mode, cores))
        machine.store(wanted, self._settings)
        if self._running:
            self._changedWhileRunning = True
        self._showCores()
        if note:
            self.statusMessage.emit(note)
        self.resourcesChanged.emit(wanted.as_dict())
        return {**wanted.as_dict(), 'note': note}

    def setRunning(self, running: bool) -> None:
        """While a run goes, a change says it applies from the next run."""
        self._running = bool(running)
        if not running:
            self._changedWhileRunning = False
        self._showCores()

    def lowerToMachine(self) -> str:
        """On open: cores above what this machine has are lowered; the
        status line is returned (and emitted) once, '' when nothing moved."""
        held = self.resources()
        wanted, note = machine.lowered(held)
        if note:
            machine.store(wanted, self._settings)
            self._showCores()
            self.statusMessage.emit(note)
        return note

    def readout(self) -> dict:
        held = self.resources()
        return {'route': self.routeText(), 'target_solver': self._target,
                'engine_id': self._engine, 'size_preset': self._size,
                'mode': held.mode, 'cores': held.cores,
                'count': machine.count(held, self._engine or 'snappy'),
                'machine_cores': machine.machine_cores(),
                'cores_text': self.coresText(),
                'tooltip': self.coresTooltip()}
