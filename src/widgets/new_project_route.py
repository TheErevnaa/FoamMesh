#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Plan 54 R1: the Target and Mesher rows of a sheet that makes a case.

A case gets its target (OpenFOAM or SU2) and its mesher (snappyHexMesh or
Gmsh) when it is made (Plan 54 section 4.1). These two rows are that choice,
on the project sheet in *create* mode, on the import sheet when the import
makes the case, and on the FoamCAD load's sheet.

* SU2 allows Gmsh only: snappyHexMesh is shown disabled with the reason, and
  the choice moves to Gmsh. Back on OpenFOAM both are offered and the mesher
  stays as it was.
* Each mesher row has one status line (runtime found or not found) and a
  Re-probe button (R0 decisions 5 and 6). A mesher whose runtime is not found
  can still be chosen; Generate refuses with the reason.

What the rows write: ``mesh/targetSolver`` and ``mesh/engine``, by the caller,
in the write that makes the case (``core.case.route``). The local API gives
the same two as ``target_solver`` and ``engine_id`` of the creating routes and
reads the status line with ``mesh.engine.probe``.

The rows put nothing on disk; the probe is ``core.case.route.probe_mesher``,
run on a worker thread.
"""
import threading
import weakref

from PySide6.QtCore import QObject, QTimer, Signal
from PySide6.QtWidgets import (QButtonGroup, QDialog, QFormLayout, QGridLayout,
                               QHBoxLayout, QLabel, QPushButton, QRadioButton,
                               QSizePolicy, QWidget)


def _name(text: str) -> str:
    return text[:1].upper() + text[1:]


class _ProbeRelay(QObject):
    """Carries a worker thread's probe answer back to the GUI thread.

    One for the application and never destroyed, as the disk-check relay of
    the project sheet is: a probe of a cold runtime may answer long after the
    sheet that asked is gone.
    """
    answered = Signal(object)

    def __init__(self):
        super().__init__()
        self.answered.connect(self._deliver)

    def _deliver(self, answer):
        ref, token, reports = answer
        rows = ref()
        if rows is None:
            return
        try:
            from shiboken6 import isValid
            if isValid(rows):
                rows._probeAnswered(token, reports)
        except RuntimeError:
            pass


_relays = []


def _probeRelay():
    if not _relays:
        _relays.append(_ProbeRelay())
    return _relays[0]


def defaultProbe(engine_id, target_solver, refresh=False) -> dict:
    """The probe of the application's own runtimes (may take seconds)."""
    from foammesh.app import app
    from foammesh.core.case import route as case_route
    return case_route.probe_mesher(
        engine_id, target_solver, app.capabilities, refresh=refresh)


class ProjectRouteRows(QObject):
    """The Target row and the Mesher row, put into a form at *row*.

    *route* is the pair shown first (``{engine_id, target_solver}`` or a
    ``core.case.route.Route``); left out or not an allowed pair, it is
    OpenFOAM + snappyHexMesh. *probe* is ``probe(engine_id, target_solver,
    refresh) -> dict`` and may block (it runs on a worker thread); left out,
    the application's runtimes are probed. *meshers* limits the meshers that
    can be chosen (a FoamCAD model carries geometry for one or both), each
    with *meshersReason* shown on the ones left out. *fixed* shows the pair
    without letting it be changed.
    """

    #: engine_id, target_solver
    routeChanged = Signal(str, str)

    #: DP-7083. How long a mesher's status line waits for its probe. The
    #: OpenFOAM identity probe allows a cold WSL start 180 s and the Gmsh
    #: session 60 s; past both, the line says so instead of waiting on.
    PROBE_LIMIT_SECONDS = 200.0

    def __init__(self, form: QFormLayout, row: int = 0, route=None, *,
                 probe=None, meshers=None, meshersReason: str = '',
                 fixed: bool = False, fixedReason: str = ''):
        host = form.parentWidget()
        super().__init__(host)
        from foammesh.core.case import route as case_route
        self._routes = case_route
        self._probe = probe or defaultProbe
        self._fixed = bool(fixed)
        self._fixedReason = fixedReason
        self._offered = (tuple(meshers) if meshers
                         else tuple(case_route.MESHERS))
        self._offeredReason = meshersReason
        self._probeToken = 0
        self._probeStarted = False
        #: ``{engine_id: report}`` of the last probe, for the target shown.
        self._reports = {}

        first = case_route.resolve(last=route)
        if first.engine_id not in self._offered:
            first = case_route.resolve(self._offered[0], last=first)

        # -- Target ------------------------------------------------------ #
        self._targetCell = QWidget(host)
        self._targetCell.setObjectName('projectTarget')
        targets = QHBoxLayout(self._targetCell)
        targets.setContentsMargins(0, 0, 0, 0)
        self._targetGroup = QButtonGroup(self._targetCell)
        self._targetButtons = {}
        for target in case_route.TARGETS:
            button = QRadioButton(case_route.target_name(target),
                                  self._targetCell)
            button.setObjectName(f'projectTarget{_name(target)}')
            button.setProperty('targetSolver', target)
            button.setChecked(target == first.target_solver)
            self._targetGroup.addButton(button)
            self._targetButtons[target] = button
            targets.addWidget(button)
        targets.addStretch(1)
        self._targetLabel = QLabel(self.tr('Target'), host)
        self._targetLabel.setObjectName('projectTargetLabel')
        self._targetLabel.setBuddy(
            self._targetButtons[case_route.TARGETS[0]])
        self._targetCell.setToolTip(self.tr(
            'The solver the mesh is made for. SU2 is meshed by Gmsh only.'))

        # -- Mesher ------------------------------------------------------ #
        self._mesherCell = QWidget(host)
        self._mesherCell.setObjectName('projectMesher')
        grid = QGridLayout(self._mesherCell)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setColumnStretch(1, 1)
        self._mesherGroup = QButtonGroup(self._mesherCell)
        self._mesherButtons = {}
        self._statusLabels = {}
        self._reprobeButtons = {}
        for index, mesher in enumerate(case_route.MESHERS):
            title = case_route.display_name(mesher)
            button = QRadioButton(title, self._mesherCell)
            button.setObjectName(f'projectMesher{_name(mesher)}')
            button.setProperty('engineId', mesher)
            button.setChecked(mesher == first.engine_id)
            self._mesherGroup.addButton(button)
            self._mesherButtons[mesher] = button
            status = QLabel(self._mesherCell)
            status.setObjectName(f'projectMesher{_name(mesher)}Status')
            status.setProperty('foammeshTone', 'muted')
            status.setWordWrap(True)
            status.setSizePolicy(QSizePolicy.Policy.Ignored,
                                 QSizePolicy.Policy.Minimum)
            status.setAccessibleName(
                self.tr('{0} runtime').format(title))
            self._statusLabels[mesher] = status
            reprobe = QPushButton(self.tr('Re-probe'), self._mesherCell)
            reprobe.setObjectName(f'projectMesher{_name(mesher)}Reprobe')
            reprobe.setAutoDefault(False)
            reprobe.setToolTip(self.tr(
                'Look for the {0} runtime again').format(title))
            reprobe.setAccessibleName(
                self.tr('Re-probe {0}').format(title))
            reprobe.clicked.connect(
                lambda _checked=False, engine=mesher: self.reprobe(engine))
            self._reprobeButtons[mesher] = reprobe
            # DP-9545. The line stands under its mesher on the whole width:
            # between the two it had 108 px on the Import sheet.
            grid.addWidget(button, 2 * index, 0)
            grid.addWidget(reprobe, 2 * index, 2)
            grid.addWidget(status, 2 * index + 1, 0, 1, 3)
        self._mesherLabel = QLabel(self.tr('Mesher'), host)
        self._mesherLabel.setObjectName('projectMesherLabel')
        self._mesherLabel.setBuddy(
            self._mesherButtons[case_route.MESHERS[0]])

        form.insertRow(row, self._targetLabel, self._targetCell)
        form.insertRow(row + 1, self._mesherLabel, self._mesherCell)

        self._targetGroup.buttonToggled.connect(self._targetToggled)
        self._mesherGroup.buttonToggled.connect(self._mesherToggled)
        self._sync()

    # -- what the rows say ------------------------------------------------- #

    def targetSolver(self) -> str:
        for target, button in self._targetButtons.items():
            if button.isChecked():
                return target
        return self._routes.TARGETS[0]

    def engineId(self) -> str:
        for mesher, button in self._mesherButtons.items():
            if button.isChecked():
                return mesher
        return self._routes.MESHERS[0]

    def route(self):
        """The pair chosen, a ``core.case.route.Route``."""
        return self._routes.Route(self.engineId(), self.targetSolver())

    def setRoute(self, engine_id=None, target_solver=None) -> None:
        """Choose as a click would. A pair that cannot work raises
        ``ValueError`` with the reason and changes nothing."""
        wanted = self._routes.resolve(engine_id, target_solver,
                                      last=self.route())
        if wanted.engine_id not in self._offered:
            raise ValueError(self._offeredReason or self.tr(
                '{0} cannot be chosen here.').format(
                    self._routes.display_name(wanted.engine_id)))
        if self._fixed and wanted != self.route():
            raise ValueError(self._fixedReason or self.tr(
                'The target and the mesher cannot be changed here.'))
        self._targetButtons[wanted.target_solver].setChecked(True)
        self._mesherButtons[wanted.engine_id].setChecked(True)

    def mesherReason(self, engine_id) -> str:
        """Why *engine_id* cannot be chosen now, or ``''``."""
        if engine_id not in self._offered:
            return self._offeredReason or self.tr(
                '{0} cannot be chosen here.').format(
                    self._routes.display_name(engine_id))
        reason = self._routes.refusal(engine_id, self.targetSolver())
        if reason:
            return self.tr('{0}.').format(reason.rstrip('.'))
        return ''

    def statusText(self, engine_id) -> str:
        """The one line under the mesher *engine_id*."""
        return self._statusLabels[engine_id].text()

    def readout(self) -> dict:
        """The rows as shown: the pair, and for each mesher whether it can
        be chosen, why not, and its status line."""
        return {
            'target_solver': self.targetSolver(),
            'engine_id': self.engineId(),
            'fixed': self._fixed,
            'meshers': [{
                'engine_id': mesher,
                'enabled': self._mesherButtons[mesher].isEnabled(),
                'reason': self.mesherReason(mesher),
                'status': self.statusText(mesher),
                'available': (self._reports.get(mesher) or {}).get(
                    'available'),
            } for mesher in self._routes.MESHERS],
        }

    def widgets(self) -> tuple:
        """The label and the cell of each row, for a host that hides them."""
        return (self._targetLabel, self._targetCell,
                self._mesherLabel, self._mesherCell)

    # -- choosing ---------------------------------------------------------- #

    def _targetToggled(self, button, checked):
        if not checked:
            return
        target = self.targetSolver()
        if self._routes.refusal(self.engineId(), target) \
                or self.engineId() not in self._offered:
            for mesher in self._offered:
                if not self._routes.refusal(mesher, target):
                    self._mesherButtons[mesher].setChecked(True)
                    break
        self._sync()
        # The probe's answer depends on the target (Gmsh needs checkMesh
        # only for OpenFOAM), so the lines are asked for again.
        if self._probeStarted:
            self.startProbes()
        self.routeChanged.emit(self.engineId(), target)

    def _mesherToggled(self, button, checked):
        if checked:
            self.routeChanged.emit(self.engineId(), self.targetSolver())

    def _sync(self):
        """Enable what the target allows and write each status line."""
        from shiboken6 import isValid
        if not isValid(self._targetCell):
            return                      # the box is gone (DP-7228)
        for target, button in self._targetButtons.items():
            usable = any(not self._routes.refusal(mesher, target)
                         for mesher in self._offered)
            button.setEnabled(usable and not self._fixed)
            button.setToolTip(
                self._fixedReason if self._fixed else
                '' if usable else self._offeredReason)
        for mesher, button in self._mesherButtons.items():
            reason = self.mesherReason(mesher)
            button.setEnabled(not reason and not self._fixed)
            button.setToolTip(reason or (self._fixedReason
                                         if self._fixed else ''))
            self._reprobeButtons[mesher].setEnabled(not reason)
            self._statusLabels[mesher].setText(
                reason or self._runtimeText(mesher))
            self._statusLabels[mesher].setToolTip(
                self._statusLabels[mesher].text())

    def _runtimeText(self, mesher) -> str:
        report = self._reports.get(mesher)
        if report is None:
            return ''
        if report.get('status') == 'pending':
            return self.tr('Looking for the runtime…')
        if report.get('available'):
            version = str(report.get('version') or '').strip()
            return (self.tr('Runtime found ({0}).').format(version)
                    if version else self.tr('Runtime found.'))
        reason = str(report.get('reason') or '').strip().rstrip('.')
        return (self.tr('Runtime not found: {0}. It can still be chosen; '
                        'Generate will need it.').format(reason)
                if reason else
                self.tr('Runtime not found. It can still be chosen; '
                        'Generate will need it.'))

    # -- the runtime status lines ------------------------------------------ #

    def startProbes(self, refresh: bool = False, only=None) -> None:
        """Ask for the status line of each mesher (or of *only*), off the
        GUI thread. An answer for an older question is dropped."""
        self._probeStarted = True
        self._probeToken += 1
        token = self._probeToken
        target = self.targetSolver()
        meshers = [mesher for mesher in self._routes.MESHERS
                   if only in (None, mesher)
                   and not self._routes.refusal(mesher, target)]
        for mesher in meshers:
            self._reports[mesher] = {'status': 'pending'}
        for mesher in self._routes.MESHERS:
            if mesher not in meshers and only is None:
                self._reports.pop(mesher, None)
        self._sync()
        if not meshers:
            return
        relay = _probeRelay()
        ref = weakref.ref(self)
        probe = self._probe

        # DP-7083. One worker probed every mesher and answered once, so a
        # probe that never returned (MEASURED on ERE-2: a second case in one
        # window, 15 min) left both rows at "Looking for the runtime..." and
        # no time limit ended it. Each mesher is asked on its own now and
        # answers as soon as it knows; one that has not answered in
        # PROBE_LIMIT_SECONDS is said to be not found, with that reason, and
        # Re-probe asks again. A late answer to the same question still
        # replaces the line.
        def work(mesher):
            try:
                report = dict(probe(mesher, target, refresh))
            except Exception as error:  # noqa: BLE001 - a status line
                report = {'engine_id': mesher, 'available': False,
                          'reason': str(error) or type(error).__name__,
                          'status': 'ready'}
            try:
                relay.answered.emit((ref, token, {mesher: report}))
            except RuntimeError:
                pass

        for mesher in meshers:
            threading.Thread(target=work, args=(mesher,),
                             name=f'ProjectRouteRows probe {mesher}',
                             daemon=True).start()
        # Owned by these rows, so a box closed before the limit takes its
        # timer with it (DP-7228).
        QTimer.singleShot(int(self.PROBE_LIMIT_SECONDS * 1000), self,
                          lambda: self._probeTimedOut(token))

    def reprobe(self, engine_id=None) -> None:
        """The Re-probe button of *engine_id*: look for its runtime again."""
        self.startProbes(refresh=True, only=engine_id)

    def setProbeReport(self, engine_id, report) -> None:
        """Show *report* as the status of *engine_id* (the probe's answer)."""
        self._reports[engine_id] = dict(report or {})
        self._sync()
        self._makeRoom()

    def _probeTimedOut(self, token):
        if token != self._probeToken:
            return
        late = [mesher for mesher, report in self._reports.items()
                if (report or {}).get('status') == 'pending']
        for mesher in late:
            self._reports[mesher] = {
                'engine_id': mesher, 'available': False, 'status': 'ready',
                'timed_out': True,
                'reason': self.tr(
                    'the runtime did not answer within {0:g} s; press '
                    'Re-probe to ask again').format(self.PROBE_LIMIT_SECONDS)}
        if late:
            self._sync()
            self._makeRoom()

    def _probeAnswered(self, token, reports):
        if token != self._probeToken:
            return
        for mesher, report in reports.items():
            self._reports[mesher] = report
        self._sync()
        self._makeRoom()

    def _makeRoom(self):
        """DP-9545. The answer comes after the box took its size; a longer
        line was cut above and below."""
        from shiboken6 import isValid
        from .grow_to_fit import grow_to_fit
        if not isValid(self._mesherCell):
            return
        box = self._mesherCell.window()
        if isinstance(box, QDialog) and box.isVisible():
            grow_to_fit(box)
