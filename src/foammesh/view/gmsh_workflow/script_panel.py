"""The script of the model in the Gmsh session (Plan 41 GN19).

Four things, one panel, no dialog box:

* **Script view.**  The Python and ``.geo`` equivalent of what the session did,
  from the calls it recorded (:mod:`foammesh.core.gmsh.script_export`), with
  "Save script".  Read-only for Python.
* **Edit and reload (G-12).**  The ``.geo`` view is editable; "Reload model
  from this script" writes it beside the project and opens it in the session.
  "Open .geo" opens a script of the user's own.
* **Run script (T-08, Plan 41 Q5).**  A Python script or ``.geo`` lines run on
  the live model.  The script is on screen and a confirm strip in the panel
  asks first; nothing runs on a single press.
* **ONELAB parameters (S-01).**  The ``DefineConstant`` parameters of an opened
  ``.geo`` as controls (number, choice, text); "Run again" (or every change,
  when "Re-run on change" is on) clears the model and reads the script again
  with the values.

Every call to the session runs on a worker thread; the answer arrives on a
signal.
"""
from __future__ import annotations

import math
import threading
from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDoubleSpinBox, QFileDialog, QFormLayout,
    QHBoxLayout, QLabel, QLineEdit, QPlainTextEdit, QPushButton, QVBoxLayout,
    QWidget)

from foammesh.core import display_unit
from foammesh.core.facade.domain_operations import TaskLockedError
from foammesh.view.main_window.flow_layout import FlowLayout
from foammesh.view.theming.metrics import CompactDoubleSpinBox
from foammesh.view.widgets.answer_label import AnswerLabel, bring_into_view
from foammesh.view.widgets.enable_in_place import enable_in_place
from foammesh.core.quantities import count_text
from foammesh.core.gmsh import checkpoints
from foammesh.core.gmsh import script_export as export
from widgets import async_dialog

from .shared_pick import follow_model

PYTHON, GEO = 'python', 'geo'
NO_SESSION = ('There is no Gmsh session yet; generate or build something on '
              'the Gmsh pages first.')

#: DP-7144. Plan 59 r3 (lane G2-2): after importing and meshing duct.step the
#: panel said the script "appears as the model is built and meshed" and stayed
#: empty; it recorded 37 calls only after a Merge. The script is the Gmsh
#: model session's (Open/Merge, Build solid, Gmsh tools, scripts run here);
#: the Generate step meshes in a batch job of its own, which it never held.
NOTHING_RECORDED = (
    'Nothing has been recorded yet. This script holds the calls made on the '
    'Gmsh model: Open or Merge, Build solid, the Gmsh tools and scripts '
    'run here. Generate meshes in a run of its own, which is not recorded '
    'here; its settings are in job.json in the run\'s folder.')


def _choiceLabels(row: dict) -> dict:
    """``{0: 'box'}`` of a parameter; Gmsh gives them as ``{'box': 0}``.

    DP-7828. They were looked up the other way round, so the list offered
    0 and 1 for the names the script gives.
    """
    return {value: label for label, value in (row.get('labels') or {}).items()}


class _Cancelled(RuntimeError):
    """A script action was cancelled; ``problem``: why the model is not back,
    or ``''``."""

    def __init__(self, problem: str):
        super().__init__('Cancelled. ' + (
            problem[:1].upper() + problem[1:].rstrip('.') + '.'
            if problem else 'The model is as it was.'))
        self.problem = problem


class GmshScriptPanel(QWidget):
    """Script view, editor, console and ONELAB parameters of the session."""

    #: A session call finished: ``(what, result)``.
    finished = Signal(str, object)
    #: A call failed: the sentence.
    failed = Signal(str)
    _done = Signal(str, object, object)

    def __init__(self, controller_getter, parent=None, *, case_path=None,
                 open_case=lambda: None, unlock=None, make_controller=None):
        super().__init__(parent)
        self.setObjectName('gmshScriptPanel')
        self._controller_getter = controller_getter
        #: DP-8427. Makes the controller of the open case where none is yet.
        self._make_controller = make_controller
        self._case_path = case_path
        #: DP-8030. The case that is open, as ``(id, folder)``, or None.
        self._open_case = open_case
        self._shownCase = open_case()
        #: DP-8421. ``(task id, then)``: asks a person to unlock the step.
        self._unlock = unlock
        self._byHand = False
        self._typed: dict = {}
        self._running = None
        #: DP-8686. The case, as ``open_case`` gives it, a run was started in.
        self._ranIn = None
        self._busy = False
        self._geoPath = ''
        self._params: dict = {}
        self._paramControls: dict = {}
        self._paramRows: list = []
        self._pending = None
        self._script = export.Script('')

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)

        # DP-8006. The rows wrap: on one line they were wider than the
        # settings column, and the whole page was cut at its right edge.
        row = FlowLayout()
        self._language = QComboBox(self)
        self._language.setObjectName('gmshScriptLanguage')
        self._language.setToolTip(self.tr(
            'Show the script of the model as Python or as Gmsh .geo'))
        self._language.setAccessibleName(self.tr('Script format'))
        self._language.addItem(self.tr('Python'), PYTHON)
        self._language.addItem(self.tr('.geo'), GEO)
        self._refreshButton = QPushButton(self.tr('Refresh'), self)
        self._refreshButton.setObjectName('gmshScriptRefresh')
        self._save = QPushButton(self.tr('Save script…'), self)
        self._save.setObjectName('gmshScriptSave')
        # Plan 48 GM5: take back the last geometry command; the session
        # rebuilds the model from the commands before it.
        self._removeLast = QPushButton(self.tr('Remove last command'), self)
        self._removeLast.setObjectName('gmshScriptRemoveLast')
        self._removeLast.setToolTip(self.tr(
            'Take back the last geometry command and rebuild the model '
            'from the ones before it'))
        self._removeLast.clicked.connect(
            lambda: self._pressed(self.removeLastCommand))
        row.addWidget(self._language)
        row.addWidget(self._refreshButton)
        row.addWidget(self._save)
        row.addWidget(self._removeLast)
        layout.addLayout(row)

        self._note = QLabel('', self)
        self._note.setObjectName('gmshScriptNote')
        self._note.setWordWrap(True)
        layout.addWidget(self._note)

        self._view = QPlainTextEdit(self)
        self._view.setObjectName('gmshScriptView')
        self._view.setAccessibleName(self.tr('Script of the model'))
        self._view.setMinimumHeight(140)
        layout.addWidget(self._view)

        row = FlowLayout()
        self._reload = QPushButton(self.tr('Reload model from this script'),
                                   self)
        self._reload.setObjectName('gmshScriptReload')
        self._open = QPushButton(self.tr('Open .geo…'), self)
        self._open.setObjectName('gmshScriptOpen')
        row.addWidget(self._reload)
        row.addWidget(self._open)
        layout.addLayout(row)

        # ONELAB parameters of the opened script
        self._paramsHost = QWidget(self)
        self._paramsHost.setObjectName('gmshScriptParameters')
        self._paramsForm = QFormLayout(self._paramsHost)
        self._paramsForm.setContentsMargins(0, 0, 0, 0)
        self._paramsForm.setRowWrapPolicy(
            QFormLayout.RowWrapPolicy.WrapLongRows)
        layout.addWidget(self._paramsHost)
        row = FlowLayout()
        self._rerun = QCheckBox(self.tr('Re-run on change'), self)
        self._rerun.setObjectName('gmshScriptRerunOnChange')
        self._rerun.setToolTip(self.tr(
            'Run the script again each time one of its parameters changes'))
        self._rerun.setChecked(True)
        self._runAgain = QPushButton(self.tr('Run again'), self)
        self._runAgain.setObjectName('gmshScriptRunAgain')
        row.addWidget(self._rerun)
        row.addWidget(self._runAgain)
        self._paramsButtons = QWidget(self)
        self._paramsButtons.setLayout(row)
        row.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self._paramsButtons)

        # the console
        heading = QLabel(self.tr('Run a script on the model'), self)
        heading.setObjectName('gmshScriptConsoleHeading')
        layout.addWidget(heading)
        row = QHBoxLayout()
        self._consoleLanguage = QComboBox(self)
        self._consoleLanguage.setObjectName('gmshScriptConsoleLanguage')
        self._consoleLanguage.setToolTip(self.tr(
            'The language of the script typed below'))
        self._consoleLanguage.setAccessibleName(self.tr('Console script format'))
        self._consoleLanguage.addItem(self.tr('Python (gmsh API)'), PYTHON)
        self._consoleLanguage.addItem(self.tr('.geo lines'), GEO)
        row.addWidget(self._consoleLanguage)
        row.addStretch(1)
        layout.addLayout(row)
        self._console = QPlainTextEdit(self)
        self._console.setObjectName('gmshScriptConsole')
        self._console.setAccessibleName(self.tr('Script to run'))
        self._console.setPlaceholderText(self.tr(
            '# lengths are in metres\n'
            'gmsh.model.occ.addSphere(0, 0, 0, 1)\n'
            'gmsh.model.occ.synchronize()'))
        self._console.setToolTip(self.tr(
            'Lengths in the script are in metres, whatever unit the window '
            'shows'))
        self._console.setMaximumHeight(120)
        layout.addWidget(self._console)
        self._run = QPushButton(self.tr('Run script…'), self)
        self._run.setObjectName('gmshScriptRun')
        layout.addWidget(self._run)

        # the confirm strip: the script is on screen above, this asks
        self._confirm = QWidget(self)
        self._confirm.setObjectName('gmshScriptConfirm')
        strip = QHBoxLayout(self._confirm)
        strip.setContentsMargins(0, 0, 0, 0)
        self._confirmText = QLabel(self.tr(
            'Run the script above on the model in the session? It can '
            'change or delete the model.'), self._confirm)
        self._confirmText.setWordWrap(True)
        self._confirmYes = QPushButton(self.tr('Run'), self._confirm)
        self._confirmYes.setObjectName('gmshScriptConfirmRun')
        self._confirmNo = QPushButton(self.tr('Cancel'), self._confirm)
        self._confirmNo.setObjectName('gmshScriptConfirmCancel')
        strip.addWidget(self._confirmText, 1)
        strip.addWidget(self._confirmYes)
        strip.addWidget(self._confirmNo)
        self._confirm.setVisible(False)
        layout.addWidget(self._confirm)

        self._result = AnswerLabel(self)
        self._result.setObjectName('gmshScriptResult')
        self._result.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self._result)

        self._language.currentIndexChanged.connect(self.refresh)
        self._refreshButton.clicked.connect(self.refresh)
        # DP-385: `clicked` hands over its flag, which is not a path.
        self._save.clicked.connect(lambda: self.saveScript())
        self._reload.clicked.connect(
            lambda: self._pressed(self.reloadFromView))
        self._open.clicked.connect(self.chooseGeo)
        self._runAgain.clicked.connect(lambda: self._pressed(self.runAgain))
        self._run.clicked.connect(self.askToRun)
        self._confirmYes.clicked.connect(lambda: self._pressed(self.confirmRun))
        self._confirmNo.clicked.connect(self.cancelRun)
        self._done.connect(self._finish)
        self._showParameters([])
        self.refresh()

    # -- the script ----------------------------------------------------------- #

    def language(self) -> str:
        return str(self._language.currentData())

    def selectLanguage(self, language: str) -> None:
        index = self._language.findData(language)
        if index >= 0:
            self._language.setCurrentIndex(index)

    def casePath(self) -> Path | None:
        if self._case_path:
            return Path(self._case_path)
        session = self._session()
        return Path(session.case_path) if session is not None else None

    def _controllerToStart(self):
        """The controller a script starts the session of.

        DP-8427. A case that was opened again, or meshed by Generate &
        Proceed alone, has none: the panel said there was no Gmsh session
        yet, and generating again made none.
        """
        found = self._controller_getter()
        if found is None and self._make_controller is not None:
            try:
                found = self._make_controller()
            except Exception:                         # noqa: BLE001
                return None                           # no case is open
        return found

    def _session(self):
        controller = self._controller_getter()
        return getattr(controller, 'session', None) if controller else None

    def _startSession(self, controller):
        """DP-7179 (manual lane G2). After a finished run the session has
        ended, and Run script answered "There is no Gmsh session yet" on a
        meshed case. The session starts with the accepted run's mesh in it
        (with no accepted run, an empty model), as Plugins do (DP-7169).
        DP-8536: beside the window, so the panel is not asked here."""
        if controller is None:
            return None
        try:
            load = getattr(controller, 'load_accepted_mesh_if_empty', None)
            if callable(load):
                load()
            # The panel's own Gmsh session, read once as the other handlers
            # read it (never the facade's session(), DP-361).
            if getattr(controller, 'session', None) is None:
                start = getattr(controller, 'script_session', None) or getattr(
                    controller, 'ensure_session', None)
                if callable(start):
                    start()
        except Exception:                             # noqa: BLE001
            return None
        return getattr(controller, 'session', None)

    def scriptText(self) -> str:
        return self._view.toPlainText()

    # -- what the panel shows (Plan 48 PA4: the local API reads the same) ------ #

    def setScriptText(self, text: str) -> None:
        """Replace the text in the script view, as typing in it does.

        Only the ``.geo`` view is editable; the Python view is read-only.
        """
        if self._view.isReadOnly():
            raise ValueError('the Python script is read-only: choose the '
                             '.geo format to edit it')
        self._view.setPlainText(str(text))

    def isBusy(self) -> bool:
        return self._busy

    def noteText(self) -> str:
        return self._note.text()

    def resultText(self) -> str:
        return self._result.text()

    def scriptInfo(self) -> dict:
        """The numbers and sentence under the format box."""
        return {'calls': self._script.calls,
                'rebuildable': bool(self._script.rebuildable),
                'gaps': list(self._script.gaps)}

    def canSave(self) -> bool:
        return self._save.isEnabled()

    def canReload(self) -> bool:
        return self._reload.isEnabled() and not self._busy

    def geoPath(self) -> str:
        return self._geoPath

    def rerunOnChange(self) -> bool:
        return self._rerun.isChecked()

    def setRerunOnChange(self, on: bool) -> None:
        self._rerun.setChecked(bool(on))

    def parameterRows(self) -> list:
        """The ONELAB parameters shown, as the session described them."""
        return [dict(row) for row in self._paramRows]

    def isConfirming(self) -> bool:
        """The confirm strip is up (a run waits for its Run or Cancel)."""
        return self._pending is not None

    def checkParameters(self, values: dict) -> None:
        """``ValueError`` for a value the script does not offer (DP-7828).

        The controls let a person pick only what is offered; a value set
        through the API became the nearest one, or the first. A name the
        script does not define is not judged here.
        """
        rows = {row['name']: row for row in self._paramRows}
        for name, value in values.items():
            row = rows.get(name)
            if row is None:
                continue
            now = self.parameterValues()[name]
            if row.get('readOnly'):
                if value != now:
                    raise ValueError(
                        f'{name} is set by the script ({now}) and cannot be '
                        'changed')
                continue
            if row['type'] == 'string':
                continue
            try:
                number = float(value)
            except (TypeError, ValueError):
                number = float('nan')
            if not math.isfinite(number):
                raise ValueError(f'{name} is a number; got {value!r}')
            choices = row.get('choices') or []
            if choices:
                if not any(float(choice) == number for choice in choices):
                    labels = _choiceLabels(row)
                    raise ValueError(
                        f'{name} can be ' + ', '.join(
                            f'{choice:g} ({labels[choice]})'
                            if choice in labels else f'{choice:g}'
                            for choice in choices) + f'; got {value}')
                continue
            # Gmsh says "no limit" as 1e200.
            low, high = (
                None if limit is None or abs(limit) >= 1e200 else limit
                for limit in (row.get('min'), row.get('max')))
            if (low is not None and number < float(low)
                    or high is not None and number > float(high)):
                raise ValueError(
                    f'{name} must be ' + (
                        f'at least {low:g}' if high is None
                        else f'at most {high:g}' if low is None
                        else f'from {low:g} to {high:g}') + f'; got {value}')

    def setParameters(self, values: dict, *, run: bool = True) -> None:
        """Set several ONELAB controls, then run once (as "Run again").

        A person changing one control with "Re-run on change" on runs the
        script after each; setting many at once runs it after all of them.
        """
        for name in values:
            if name not in self._paramControls:
                raise KeyError(name)
        self.checkParameters(values)
        for name, value in values.items():
            control = self._paramControls[name]
            control.blockSignals(True)
            try:
                self.setParameter(name, value)
            finally:
                control.blockSignals(False)
        if run:
            self.runAgain()

    def endIfClosed(self) -> None:
        """DP-8686. The case a run was started in is not open any more: the
        run is answered now. What it still says is of no case (DP-8030)."""
        ran, now = self._ranIn, self._open_case()
        if self._busy and ran is not None and (
                now is None or now[0] != ran[0]):
            self._running, self._busy = None, False
            enable_in_place(self._run, not self._confirm.isVisible())
            self._fail(self.tr('The case was closed.'))

    def _moved(self) -> bool:
        """DP-8686. Whether the panel still showed another case than the one
        that is open. It shows the open one now, so what was asked for was
        meant for the other."""
        if not self.followCase():
            return False
        self.refresh()
        self._fail(self.tr('Another case is open now, and the script shown '
                           'was of the case before. Nothing was run.'))
        return True

    def followCase(self) -> bool:
        """DP-8030. Another case is open: the answer, the parameters and the
        script typed for the one before go with it. What was typed is there
        again when that case is. ``True`` when there was another one."""
        self.endIfClosed()
        now, before = self._open_case(), self._shownCase
        if now is None:
            return False
        self._shownCase = now
        if before is None or now[0] == before[0] or now[1] == before[1]:
            return False          # saved as another file, or opened again
        self._typed[before[1]] = (self.consoleLanguage(),
                                  self._console.toPlainText())
        self._running, self._busy = None, False
        self.cancelRun()
        self.setConsole(*self._typed.pop(
            now[1], (self.consoleLanguage(), '')))
        self._geoPath = ''
        self._showParameters([])
        self._result.setText('')
        return True

    def refresh(self, *_args) -> None:
        """Rebuild the view from the calls the session recorded."""
        self.followCase()
        case = self.casePath()
        calls = export.read_calls(case) if case else []
        geo = self.language() == GEO
        script = export.to_geo(calls) if geo else export.to_python(calls)
        self._script = script
        self._view.setPlainText(script.text if calls else '')
        self._view.setReadOnly(not geo)
        self._reload.setEnabled(geo and bool(calls) and not self._busy)
        self._save.setEnabled(bool(calls))
        if not calls:
            self._note.setText(self.tr(NOTHING_RECORDED))
        elif script.rebuildable:
            self._note.setText(self.tr(
                '{0}. This script rebuilds the model in bare Gmsh.'
            ).format(count_text(script.calls, 'call')))
        else:
            self._note.setText(self.tr(
                '{0}, {1} not in this script: {2}').format(
                    count_text(script.calls, 'call'), len(script.gaps),
                    '; '.join([*dict.fromkeys(script.gaps)][:3])))
        self._note.setProperty(
            'foammeshStatus', '' if (not calls or script.rebuildable)
            else 'warning')

    def showEvent(self, event):
        super().showEvent(event)
        self.refresh()

    def removeLastCommand(self) -> None:
        """"Remove last script command": the session rebuilds the model
        without the last geometry command."""
        controller = self._controller_getter()
        if controller is None:
            self._fail(self.tr('There is no project to remove a command '
                               'from.'))
            return

        def work():
            builder = controller.builder()
            case_path = getattr(controller, 'case_path', None)
            if case_path is not None:
                checkpoints.bind(builder, case_path)
            return checkpoints.remove_last(builder)

        self._background('remove_last', work)

    def saveScript(self, path: str | None = None) -> str:
        """Write the view to a file; the path (empty when cancelled, and
        while the dialog is open: Plan 50 IP19 asks without a nested event
        loop and writes once answered)."""
        geo = self.language() == GEO
        if not path:
            case = self.casePath()
            from foammesh.core.case import project as projects
            start = str(projects.person_folder(case, Path.home())
                        / ('mesh.geo' if geo else 'mesh.py'))
            result = []
            async_dialog.getSaveFileName(
                self, self.tr('Save script'), start,
                self.tr('Gmsh script (*.geo)') if geo
                else self.tr('Python (*.py)'),
                then=lambda chosen, _filter: chosen and result.append(
                    self.saveScript(chosen)))
            return result[0] if result else ''
        try:
            beside = export.save_script(path, self.scriptText(),
                                        self.casePath(), self._hostPath)
        except OSError as error:                             # DP-7971
            self._result.setText(str(error))
            return ''
        said = self.tr('Saved {0}.').format(path)
        if beside:
            said += ' ' + self.tr(
                'What it reads is beside it: {0}.').format(
                    ', '.join(copy.name for copy in beside))
        self._result.setText(said)
        return path

    def _hostPath(self, path: str) -> str:
        """The name on this computer of a path in the script."""
        profile = getattr(self._session(), 'profile', None)
        return path if profile is None else profile.host_path(
            path, near=self.casePath())

    # -- edit and reload ------------------------------------------------------ #

    def _runtime(self, path: str | Path) -> str:
        session = self._session()
        return session.runtime_path(path) if session is not None else str(path)

    def reloadFromView(self) -> None:
        """Write the edited ``.geo`` beside the project and open it."""
        if self._moved():
            return
        case = self.casePath() or getattr(
            self._controllerToStart(), 'case_path', None)
        if case is None:
            self._fail(self.tr(NO_SESSION))
            return
        self.openGeo(export.save_text(export.model_geo_path(case),
                                      self.scriptText()))

    def chooseGeo(self) -> None:
        case = self.casePath()
        # Plan 50 IP19: no nested event loop.
        async_dialog.getOpenFileName(
            self, self.tr('Open .geo'), str(case or Path.home()),
            self.tr('Gmsh script (*.geo)'),
            then=lambda path, _filter: path and self._pressed(
                lambda: self.openGeo(path)))

    def openGeo(self, path: str, values: dict | None = None) -> None:
        """Replace the model with the script *path* (ONELAB values optional)."""
        if self.followCase():
            self.refresh()
        session, controller = self._session(), self._controllerToStart()
        if session is None and not hasattr(controller, 'open_script'):
            self._fail(self.tr(NO_SESSION))     # else it starts one itself
            return
        self._geoPath = str(path)
        if hasattr(controller, 'open_script'):
            # DP-8042. The controller has to know what the model is now.
            self._background('open',
                             lambda: controller.open_script(path, values))
            return
        runtime = self._runtime(path)
        if values:
            self._background('open', lambda: session.call(
                'session.onelab_run', runtime, values))
        else:
            def work():
                opened = session.call('session.open', runtime)
                opened['parameters'] = session.call(
                    'session.onelab_parameters')['parameters']
                return opened
            self._background('open', work)

    # -- ONELAB parameters ---------------------------------------------------- #

    def parameterNames(self) -> list:
        return list(self._paramControls)

    def parameterValues(self) -> dict:
        values = {}
        for name, control in self._paramControls.items():
            if isinstance(control, QDoubleSpinBox):
                values[name] = control.value()
            elif isinstance(control, QComboBox):
                values[name] = control.currentData()
            else:
                values[name] = control.text()
        return values

    def setParameter(self, name: str, value) -> None:
        control = self._paramControls[name]
        if isinstance(control, QDoubleSpinBox):
            control.setValue(float(value))
        elif isinstance(control, QComboBox):
            control.setCurrentIndex(max(0, control.findData(value)))
        else:
            control.setText(str(value))

    def _showParameters(self, parameters: list) -> None:
        while self._paramsForm.rowCount():
            self._paramsForm.removeRow(0)
        self._paramControls = {}
        self._paramRows = [dict(item) for item in parameters]
        for item in parameters:
            name = item['name']
            values = item.get('values') or [0]
            choices = item.get('choices') or []
            if item['type'] == 'string':
                control = QLineEdit(str(values[0]), self)
                control.editingFinished.connect(self._parameterChanged)
            elif choices:
                control = QComboBox(self)
                labels = _choiceLabels(item)
                for choice in choices:
                    control.addItem(str(labels.get(choice, choice)), choice)
                control.setCurrentIndex(max(0, control.findData(values[0])))
                control.currentIndexChanged.connect(self._parameterChanged)
            else:
                control = CompactDoubleSpinBox(self)
                control.setDecimals(6)
                low = item.get('min')
                high = item.get('max')
                control.setRange(-1e12 if low is None else float(low),
                                 1e12 if high is None else float(high))
                if item.get('step'):
                    control.setSingleStep(float(item['step']))
                control.setValue(float(values[0]))
                control.valueChanged.connect(self._parameterChanged)
            control.setObjectName('gmshScriptParam_' + name.replace('/', '_'))
            control.setAccessibleName(item.get('label') or name)
            if item.get('readOnly'):
                control.setEnabled(False)
            self._paramControls[name] = control
            caption = QLabel(item.get('label') or name, self)
            caption.setWordWrap(True)
            caption.setBuddy(control)
            self._paramsForm.addRow(caption, control)
        shown = bool(parameters)
        self._paramsHost.setVisible(shown)
        self._paramsButtons.setVisible(shown)

    def _parameterChanged(self, *_args) -> None:
        if self._rerun.isChecked() and not self._busy:
            self._pressed(self.runAgain)

    def runAgain(self) -> None:
        if self._moved():
            return
        if not self._geoPath:
            self._fail(self.tr('Open a .geo first.'))
            return
        self.openGeo(self._geoPath, self.parameterValues())

    # -- run a script --------------------------------------------------------- #

    def consoleLanguage(self) -> str:
        return str(self._consoleLanguage.currentData())

    def setConsole(self, language: str, text: str) -> None:
        index = self._consoleLanguage.findData(language)
        if index >= 0:
            self._consoleLanguage.setCurrentIndex(index)
        self._console.setPlainText(text)

    def askToRun(self) -> None:
        """Show the confirm strip; the script is the text above it."""
        if not self._console.toPlainText().strip():
            self._fail(self.tr('Type the script to run first.'))
            return
        # The panel's own Gmsh session (None until the model is open), read
        # once as the other handlers do; not the facade's session(), which
        # raises with no case open (DP-361).
        # DP-8536. Only asked for here: Gmsh starts with the Yes, beside the
        # window. It started at this press and held the window for 1.8 s.
        if self._session() is None and self._controllerToStart() is None:
            self._fail(self.tr(NO_SESSION))
            return
        self._pending = (self.consoleLanguage(),
                         self._console.toPlainText())
        self._confirm.setVisible(True)
        bring_into_view(self._confirm)
        enable_in_place(self._run, False)
        self._console.setReadOnly(True)

    def cancelRun(self) -> None:
        self._pending = None
        self._confirm.setVisible(False)
        enable_in_place(self._run, True)
        self._console.setReadOnly(False)

    def confirmRun(self) -> None:
        if self._moved():
            return
        pending, self._pending = self._pending, None
        self.cancelRun()
        if not pending:
            return
        language, text = pending
        op = 'session.script' if language == PYTHON else 'session.geo_lines'
        controller = self._controllerToStart()
        refusal = self.tr(NO_SESSION)

        def work():
            session = getattr(controller, 'session', None) \
                or self._startSession(controller)
            if session is None:
                raise RuntimeError(refusal)
            if hasattr(controller, 'run_script'):                # DP-8329
                return controller.run_script(op, text)
            return session.call(op, text)
        self._background('run', work)

    # -- the worker ----------------------------------------------------------- #

    def _pressed(self, act) -> None:
        """*act* was asked for at the window, where a question can be put."""
        self._byHand = True
        try:
            act()
        finally:
            self._byHand = False

    def _askToUnlock(self, what: str, work, error) -> None:
        """DP-8421. The step a mesh was made from refused the change.

        This page is open only with a mesh, and the unlock the refusal
        advises closes it: nothing here could change the model any more. The
        question of the padlock is put instead, and with its Yes the script
        runs. A connected program gets the refusal alone.
        """
        case = self._open_case()

        def unlocked():
            if self._open_case() == case:
                self._background(what, work)
        self._unlock(error.details['tasks'][0], unlocked)

    def _background(self, what: str, work) -> None:
        if self.followCase():
            self.refresh()
        if self._busy:
            return
        self._busy, self._ranIn = True, self._open_case()
        self._retry = (what, work) if self._byHand and self._unlock else None
        self._result.setText(self.tr('Working…'))
        bring_into_view(self._result)
        enable_in_place(self._run, False)
        # Plan 42 SG16 (D9): a script action is a run like any other.
        from .generate_panel import beginSessionAction
        self._running = running = [beginSessionAction(
            self._controller_getter(), self.tr('Script: %s') % what)]

        def thread():
            try:
                self._done.emit(what, work(), running)
            except Exception as error:                       # noqa: BLE001
                self._done.emit(what, error, running)

        threading.Thread(target=thread, name='gmsh-script', daemon=True
                         ).start()

    def _putBack(self, what: str, running) -> None:
        """DP-8552. Gmsh was stopped: the model it had is made again."""
        from foammesh.core.facade.plan48.pa2_routes import begin_putting_back

        controller = self._controller_getter()
        self._result.setText(self.tr('Cancelled, putting the model back…'))
        running[0] = begin_putting_back(controller)

        def thread():
            try:
                controller.recover()
                said = _Cancelled('')
            except Exception as error:                       # noqa: BLE001
                said = _Cancelled(str(error) or type(error).__name__)
            self._done.emit(what, said, running)

        threading.Thread(target=thread, name='gmsh-recover', daemon=True
                         ).start()

    def _finish(self, what: str, outcome, running) -> None:
        moved = self.followCase()       # first: Cancel recovers the open case
        handle = running[0]
        if isinstance(outcome, _Cancelled) and handle is not None:
            handle.finish(not outcome.problem, outcome.problem)
            handle = None
        printed = (outcome.get('printed') if isinstance(outcome, dict)
                   else getattr(outcome, 'printed', None)) or ()
        if handle is not None:
            handle.outputs(printed)
            failed = isinstance(outcome, Exception)
            ended = handle.finish(not failed, str(outcome) if failed else '')
            if failed and ended == 'cancelled' and running is self._running \
                    and hasattr(self._controller_getter(), 'recover'):
                self._putBack(what, running)
                return
        if moved:
            self.refresh()
        if running is not self._running:
            return                # DP-8030. A script of the case before.
        self._running, self._busy = None, False
        enable_in_place(self._run, not self._confirm.isVisible())
        if isinstance(outcome, Exception):
            self._fail(str(outcome))
            follow_model()                           # what it did till then
            if self._retry and isinstance(outcome, TaskLockedError):
                self._askToUnlock(*self._retry, outcome)
            return
        if what == 'open':
            self._showParameters(outcome.get('parameters') or [])
        entities = outcome.get('entities')
        if isinstance(entities, dict):
            entities = [entities.get(str(d), entities.get(d, 0))
                        for d in range(4)]
        if isinstance(entities, list) and len(entities) == 4:
            self._result.setText(self.tr(
                'Done. The model has {0}, {1}, {2}, {3}.').format(
                    *(count_text(count or 0, name) for count, name in zip(
                        entities, ('point', 'curve', 'surface', 'volume')))))
        else:
            self._result.setText(self.tr('Done.'))
        if outcome.get('note'):                                  # DP-8659
            self._result.setText(self._result.text() + ' ' + outcome['note'])
        if printed and handle is not None:
            self._result.setText(self._result.text() + ' ' + self.tr(
                'What the script printed is in the Console.'))
        self.finished.emit(what, outcome)
        self.refresh()
        if what == 'open' or what == 'run' and outcome.get('changed'):
            self._drawModel()

    def _drawModel(self) -> None:
        """DP-8329. Show what the script made, as Build solid does, and
        nothing when it left none (DP-8589)."""
        follow_model()

    def _fail(self, sentence: str) -> None:
        self._result.setText(display_unit.in_text(sentence))
        self.failed.emit(sentence)
