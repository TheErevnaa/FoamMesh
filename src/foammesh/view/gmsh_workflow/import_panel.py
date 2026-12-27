"""Open or merge a file on the Gmsh model (Plan 41 GN5).

Gmsh's ``File > Open`` and ``File > Merge`` with every format the build reads
(``.geo``, STEP/IGES/BREP/XAO, STL/OBJ/PLY/OFF, ``.msh`` of any version, MED,
CGNS, UNV, BDF, Medit, VTK, NIfTI), and ``Mesh > Reclassify 2D``, ``Create
topology`` and ``Create geometry`` as actions on the model that is there.  A
FoamCAD model (``.foamcad``) chosen here is handed to the window, which loads
the whole file for the Gmsh route:

* **File** and **Browse**; **Open** replaces the model, **Merge** adds to it.
* **Unit** and **Scale** for STEP, IGES, BREP (the unit those formats carry is
  converted to the one chosen; BREP carries none).
* **Reclassify** takes every argument of ``classifySurfaces`` (angle, boundary,
  for reparametrisation, curve angle, export discrete) and optionally runs
  ``createGeometry`` after it; **Create topology** and **Create geometry** are
  buttons of their own.  **Close into a volume** is the recipe that turns a
  closed surface mesh back into something Gmsh can mesh in 3D.

The session work runs on a worker thread; the panel only shows what it reports.
"""
from __future__ import annotations

import threading

from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QFileDialog, QFormLayout, QFrame, QGridLayout,
    QHBoxLayout, QLabel,
    QLineEdit, QPushButton, QRadioButton, QVBoxLayout, QWidget,
)

from foammesh.core import display_unit
from foammesh.view.theming.metrics import (CompactDoubleSpinBox, GAP_TIGHT,
                                          unit_cell)
from foammesh.view.case_change import AsBuilt
from foammesh.view.widgets.answer_label import AnswerLabel
from foammesh.core.format_registry import is_foamcad
from foammesh.core.gmsh import import_formats as formats
from widgets import async_dialog


#: DP-7138. Open and Merge act on this Gmsh model; the Generate step's run
#: writes its job from the Geometry step's geometry (and the geometry build),
#: so a file opened or merged here is not in it. Merging the elbow into the
#: duct and pressing Generate meshed the duct alone (1,033 cells) and left the
#: elbow grey with nothing saying why.
NOT_IN_THE_RUN = (
    'This file is on the Gmsh model only: Generate meshes the geometry of the '
    'Geometry step, so it is not in that run and is shown unmeshed after it. '
    'To mesh it with the case, import it on the Geometry step.')

#: DP-9167. The same for a file the Geometry step does not take.
NEVER_IN_THE_RUN = (
    'This file is on the Gmsh model only and cannot be meshed with the case: '
    'the Geometry step takes STEP, IGES, BREP, STL and OBJ files only.')
_GEOMETRY_STEP = ('.step', '.stp', '.iges', '.igs', '.brep', '.stl', '.obj')

#: DP-7143. What Unit and Scale act on.
ON_THE_MODEL_ONLY = (
    'It applies to the file opened or merged here, on the Gmsh model only; '
    'Generate meshes the Geometry step\'s geometry at the unit set there.')
SCALE_HELP = (
    'Scale factor applied as the file is read (Gmsh Geometry.OCCScaling). '
    + ON_THE_MODEL_ONLY)


class _Bridge(QObject):
    done = Signal(str, object)
    failed = Signal(str)


class GmshImportPanel(QWidget):
    """File > Open / Merge and the Reclassify / topology / geometry actions."""

    opened = Signal(object)

    def __init__(self, controller_provider, entity_panel=None, parent=None):
        super().__init__(parent)
        self._provider = controller_provider
        self._entityPanel = entity_panel
        self._controller = None
        self._worker = None
        self._bridge = _Bridge(self)
        self._bridge.done.connect(self._onDone)
        self._bridge.failed.connect(self._onFailed)
        self.setObjectName('gmshImportPanel')
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)

        row = QHBoxLayout()
        self._path = QLineEdit(self)
        self._path.setObjectName('gmshImportPath')
        self._path.setAccessibleName(self.tr('File to open or merge'))
        self._path.setPlaceholderText(self.tr('A file Gmsh reads'))
        self._browse = QPushButton(self.tr('Browse…'), self)
        self._browse.setObjectName('gmshImportBrowse')
        self._browse.clicked.connect(self._chooseFile)
        row.addWidget(self._path, 1)
        row.addWidget(self._browse)
        layout.addLayout(row)

        # DP-6618 (live 2026-12-04): side by side the two choices were wider
        # than the panel ("Merge (add to the mode..." and Browse were cut).
        # They stand one under the other.
        mode = QVBoxLayout()
        mode.setSpacing(GAP_TIGHT)   # DP-194: a step of the scale
        self._open = QRadioButton(self.tr('Open (formats only Gmsh reads)'), self)
        self._open.setObjectName('gmshImportOpen')
        self._open.setChecked(True)
        self._merge = QRadioButton(self.tr('Merge (add to the model)'), self)
        self._merge.setObjectName('gmshImportMerge')
        mode.addWidget(self._open)
        mode.addWidget(self._merge)
        layout.addLayout(mode)

        form = QFormLayout()
        self._unit = QComboBox(self)
        self._unit.setObjectName('gmshImportUnit')
        self._unit.setAccessibleName(self.tr('Target unit for STEP and IGES'))
        for value, label in formats.UNITS:
            self._unit.addItem(self.tr(label), value)
        self._unit.setToolTip(self.tr(
            'STEP and IGES carry their unit and are converted to this one. '
            'BREP carries none: use the scale factor.'))
        self._scale = CompactDoubleSpinBox(self)
        self._scale.setObjectName('gmshImportScale')
        self._scale.setAccessibleName(self.tr('Scale factor on import'))
        self._scale.setDecimals(9)
        self._scale.setRange(1e-9, 1e9)
        self._scale.setValue(1.0)
        # DP-7143. Plan 59 r3 (lane G2-6): Scale 0.5, 1 and 2 on Open of
        # elbow.step then Generate gave the same 4,712 cells. The scale acts
        # on the Gmsh model this panel opens into; Generate meshes the
        # Geometry step's file (DP-7138), and its batch run holds
        # Geometry.OCCScaling at 1 (DP-631, DP-7167).
        self._scale.setToolTip(self.tr(SCALE_HELP))
        self._unit.setToolTip(self._unit.toolTip() + ' ' + self.tr(
            ON_THE_MODEL_ONLY))
        # Plan 42 SG4 (DP-1417). The prepared model is in the shared unit.
        self._unit.setCurrentIndex(self._unit.findData(formats.SHARED_UNIT))
        form.addRow(self.tr('Unit'), self._unit)
        form.addRow(self.tr('Scale'), self._scale)
        layout.addLayout(form)

        # DP-7178 (manual lane G2): "as it opens" promised that Open reads
        # an STL, and Open refuses STL and OBJ (they come in through the
        # Geometry step, or Merge). The label names where each one is read.
        self._classifyOnImport = QCheckBox(
            # DP-6618: short enough for the 360 px panel; the tooltip says
            # the rest.
            self.tr('Reclassify PLY, OFF on Open; STL, OBJ on Merge'),
            self)
        self._classifyOnImport.setObjectName('gmshImportClassifyOnOpen')
        self._classifyOnImport.setToolTip(self.tr(
            'Reclassifies a surface as it is read. '
            'Open takes the formats only Gmsh reads (PLY, OFF and others). '
            'STL and OBJ come in through the Geometry step; Merge adds one '
            'to this model and reclassifies it as it is read.'))
        layout.addWidget(self._classifyOnImport)
        self._load = QPushButton(self.tr('Open'), self)
        self._load.setObjectName('gmshImportRun')
        self._load.clicked.connect(self.run)
        layout.addWidget(self._load)
        self._merge.toggled.connect(
            lambda on: self._load.setText(
                self.tr('Merge') if on else self.tr('Open')))

        # DP-6618 (dialog review 2026-12-04). A rule above Reclassify 2D, so
        # the heading does not read as part of the Open block.
        layout.addWidget(QFrame(self, frameShape=QFrame.Shape.HLine,
                                frameShadow=QFrame.Shadow.Sunken))
        layout.addWidget(QLabel(self.tr('Reclassify 2D'), self))
        cform = QFormLayout()
        self._angle = CompactDoubleSpinBox(self)
        self._angle.setObjectName('gmshReclassifyAngle')
        self._angle.setAccessibleName(self.tr('Classification angle'))
        self._angle.setRange(0.1, 180.0)
        self._angle.setValue(self._sharedAngle())
        self._curve = CompactDoubleSpinBox(self)
        self._curve.setObjectName('gmshReclassifyCurveAngle')
        self._curve.setAccessibleName(self.tr('Curve angle'))
        self._curve.setRange(0.1, 180.0)
        self._curve.setValue(180.0)
        self._curve.setToolTip(self.tr(
            'Curves are also split where they turn by more than this; 180 '
            'degrees does not split them'))
        self._boundary = QCheckBox(self.tr('Curves on the boundary'), self)
        self._boundary.setObjectName('gmshReclassifyBoundary')
        self._boundary.setChecked(True)
        self._reparam = QCheckBox(self.tr('For reparametrisation'), self)
        self._reparam.setObjectName('gmshReclassifyReparam')
        self._reparam.setChecked(True)
        self._export = QCheckBox(self.tr('Export discrete entities'), self)
        self._export.setObjectName('gmshReclassifyExport')
        self._export.setChecked(True)
        self._geometry = QCheckBox(self.tr('Create geometry after'), self)
        self._geometry.setObjectName('gmshReclassifyCreateGeometry')
        self._geometry.setChecked(True)
        cform.addRow(self.tr('Angle'), unit_cell(self._angle, 'deg'))
        cform.addRow(self.tr('Curve angle'), unit_cell(self._curve, 'deg'))
        # Plan 48 TL: Gmsh 4.15.2 can leave createTopology (and a subset
        # Reclassify) hanging; both stop at this limit and the session stays.
        self._timeLimit = CompactDoubleSpinBox(self)
        self._timeLimit.setObjectName('gmshImportTimeLimit')
        self._timeLimit.setAccessibleName(self.tr('Time limit'))
        self._timeLimit.setDecimals(0)
        self._timeLimit.setRange(0.0, 86400.0)
        self._timeLimit.setValue(300.0)
        self._timeLimit.setToolTip(self.tr(
            'Reclassify and Create topology stop after this many seconds if '
            'Gmsh 4.15.2 does not return (it can hang in createTopology); '
            'the session is restarted with the model as it was. 0 waits '
            'without a limit.'))
        cform.addRow(self.tr('Time limit'), unit_cell(self._timeLimit, 's'))
        for widget in (self._boundary, self._reparam, self._export,
                       self._geometry):
            cform.addRow(widget)
        layout.addLayout(cform)
        # DP-6618 (live): four buttons in a row ran off the panel ("Close
        # int..."); two by two, each reads whole.
        actions = QGridLayout()
        actions.setContentsMargins(0, 0, 0, 0)
        self._reclassify = QPushButton(self.tr('Reclassify'), self)
        self._reclassify.setObjectName('gmshReclassifyRun')
        self._reclassify.clicked.connect(self.reclassify)
        self._topology = QPushButton(self.tr('Create topology'), self)
        self._topology.setObjectName('gmshCreateTopology')
        self._topology.clicked.connect(self.createTopology)
        self._createGeometry = QPushButton(self.tr('Create geometry'), self)
        self._createGeometry.setObjectName('gmshCreateGeometry')
        self._createGeometry.clicked.connect(self.createGeometry)
        self._close = QPushButton(self.tr('Close into a volume'), self)
        self._close.setObjectName('gmshCloseIntoVolume')
        self._close.setToolTip(self.tr(
            'Drop the volumes, reclassify and parametrise the surfaces, and '
            'close them with one surface loop and one volume, so the model '
            'can be meshed in 3D again'))
        self._close.clicked.connect(self.closeIntoVolume)
        for place, widget in enumerate((self._reclassify, self._topology,
                                        self._createGeometry, self._close)):
            actions.addWidget(widget, place // 2, place % 2)
        layout.addLayout(actions)

        self._status = AnswerLabel(self)
        self._status.setObjectName('gmshImportStatus')
        layout.addWidget(self._status)
        # The local API reaches this panel through the case session.
        self._api = GmshImportApi(self)
        self.registerApi()
        self._asBuilt = AsBuilt(self, but=(self._angle,))
        self._angleOwed = False

    # -- the local API ------------------------------------------------------ #

    def api(self):
        return self._api

    def registerApi(self) -> bool:
        """Tell the case session this panel is in a window (idempotent)."""
        from foammesh.core.facade.plan48 import ag_gmsh_routes
        return ag_gmsh_routes.attach(
            self, ag_gmsh_routes.IMPORT_ATTRIBUTE, self._api)

    def path(self) -> str:
        return self._path.text()

    # -- state -------------------------------------------------------------- #

    @staticmethod
    def _sharedAngle() -> float:
        """The project feature angle, the shared value (SG4)."""
        from foammesh.core.facade.feature_angle import normalise
        try:
            from foammesh.app import app
            return normalise(app.db.getValue('mesh/featureAngle'))
        except Exception:                                   # noqa: BLE001
            return normalise(None)

    def busy(self) -> bool:
        return self._worker is not None and self._worker.is_alive()

    def controller(self):
        """The open case's controller; a job in flight keeps its own.

        DP-7205. MEASURED live (1.1.16 5dae1f4f, ERE-5, lane RF2): Merge of
        elbow.stl as the second or third case in one window answered
        "session.open: FileNotFoundError ... duct-v1/foammesh/gmsh/
        script.calls.jsonl": the panel kept the first controller it was
        given, whose session records into the earlier case's folder. The
        provider follows the case (WALK-2); it is asked every time.
        """
        if self.busy() and self._controller is not None:
            return self._controller
        self._controller = self._provider()
        return self._controller

    def timeLimit(self) -> float:
        return float(self._timeLimit.value())

    def showTimeLimit(self, limits: dict) -> None:
        """Show the project's limit for Reclassify / Create topology."""
        value = limits.get('topology', limits.get('reclassify'))
        if value is not None:
            self._timeLimit.setValue(float(value))

    def _applyTimeLimit(self, controller) -> None:
        """Hand the typed limit to the project (Plan 48 TL)."""
        setter = getattr(controller, 'set_time_limit', None)
        if setter is None:
            return
        for kind in ('reclassify', 'topology'):
            setter(kind, self.timeLimit())

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self.registerApi()
        if self._angleOwed:
            self._angleOwed = False
            self._angle.setValue(self._sharedAngle())
        try:
            controller = self.controller()
            limits = getattr(controller, 'time_limits', None)
            if limits is not None and not self.busy():
                self.showTimeLimit(limits())
        except Exception:                               # noqa: BLE001
            pass

    def status(self) -> str:
        return self._status.text()

    def _say(self, text: str) -> None:
        text = display_unit.in_text(text)
        self._status.setText(text)

    def forgetCase(self) -> None:
        """DP-7933, DP-8150. The answer, the file and how it was read are of
        the case that closed."""
        self._asBuilt.putBack()
        self.setMode('open')
        self._angleOwed = True          # DP-8168: the next project's
        self._say('')

    def setPath(self, path) -> None:
        self._path.setText(str(path))

    def setMode(self, mode: str) -> None:
        (self._merge if mode == 'merge' else self._open).setChecked(True)
        self._load.setText(self.tr('Merge') if mode == 'merge'
                           else self.tr('Open'))

    def mode(self) -> str:
        return 'merge' if self._merge.isChecked() else 'open'

    def _chooseFile(self) -> None:
        # Plan 50 IP19: no nested event loop.
        async_dialog.getOpenFileName(
            self, self.tr('Open or merge a file'), '',
            formats.file_filter(self.mode()),
            then=lambda path, _filter: path and self._path.setText(path))

    def reclassifyValues(self) -> dict:
        return {'angle': self._angle.value(),
                'boundary': self._boundary.isChecked(),
                'reparametrize': self._reparam.isChecked(),
                'curve_angle': self._curve.value(),
                'export_discrete': self._export.isChecked(),
                'create_geometry': self._geometry.isChecked()}

    # -- actions ------------------------------------------------------------ #

    def run(self) -> None:
        """Open or Merge the file in the field."""
        if self.busy():
            return
        path = self._path.text().strip()
        if is_foamcad(path):
            self._receiveFoamCad(path)
            return
        options = {}
        try:
            carries_unit = (formats.classify(path).kind == 'cad'
                            and formats.extension(path) != '.xao')
        except formats.ImportRefusal:
            carries_unit = True      # plan_open names the refusal below
        if carries_unit:
            options = {'unit': self._unit.currentData(),
                       'scaling': self._scale.value()}
        if self._classifyOnImport.isChecked():
            values = self.reclassifyValues()
            options['classify_angle'] = values.pop('angle')
            options.update(values)
        mode = self.mode()
        try:
            formats.refuse_open(path, mode)
            formats.plan_open(path, mode, **options)
        except formats.ImportRefusal as error:
            self._say(str(error))
            return
        # DP-8983: no widget is read in the worker
        self._start('open', lambda c: c.open_model(path, mode, **options))

    def _receiveFoamCad(self, path: str) -> None:
        """A FoamCAD model is not opened or merged on the session.

        The window loads the whole file (geometry, names, regions and pairs)
        for the Gmsh route, as File → Import and a drop on the window do.
        """
        from foammesh.app import app
        window = getattr(app, 'window', None)
        if window is None:
            self._say(self.tr('A FoamCAD model is loaded by the FoamMesh '
                              'window, and no window is open.'))
            return
        window.receiveFoamCad(path, route='gmsh')

    def reclassify(self) -> None:
        if self.busy():
            return
        values = self.reclassifyValues()
        try:
            formats.reclassify_arguments(**values)
        except formats.ImportRefusal as error:
            self._say(str(error))
            return
        self._start('reclassify', lambda c: c.reclassify(**values))

    def createTopology(self) -> None:
        if not self.busy():
            self._start('topology', lambda c: c.create_topology())

    def createGeometry(self) -> None:
        if not self.busy():
            self._start('geometry', lambda c: c.create_geometry())

    def closeIntoVolume(self) -> None:
        if self.busy():
            return
        values = self.reclassifyValues()
        self._start('close', lambda c: c.remesh_surfaces(
            angle=values['angle'], curve_angle=values['curve_angle']))

    def _start(self, what: str, call) -> None:
        try:
            controller = self.controller()
        except Exception as error:                      # noqa: BLE001
            self._say(str(error))
            return
        self._say(self.tr('Working…'))
        if what in ('reclassify', 'topology'):
            try:
                self._applyTimeLimit(controller)
            except Exception as error:                  # noqa: BLE001
                self._say(str(error))
                return

        def work():
            try:
                self._bridge.done.emit(what, call(controller))
            except Exception as error:                  # noqa: BLE001
                self._bridge.failed.emit(str(error))

        self._worker = threading.Thread(target=work, name='gmsh-import',
                                        daemon=True)
        self._worker.start()

    def _onDone(self, what: str, result) -> None:
        self._worker = None
        self.showOutcome(what, result)

    def _onFailed(self, message: str) -> None:
        self._worker = None
        self.showFailure(message)

    def showOutcome(self, what: str, result) -> None:
        """What follows a finished action, from a click or a local-API route:
        the status line, ``opened`` and the Entity panel redraw."""
        result = result or {}
        after = result.get('after') or result.get('entities') or {}
        if what == 'open':
            counts = result.get('entities') or {}
            # DP-7206. MEASURED live (1.1.16 5dae1f4f, ERE-5, lane RF2):
            # Merge of elbow.stl with the Reclassify tick said "1 surface"
            # at Angle 15 and at 80. The session classifies after the read
            # and returns the model then under ``reclassified``; the line
            # counted the model as read, before the classification.
            classified = result.get('reclassified') or {}
            if classified.get('after'):
                counts = classified['after']
            text = self.tr(
                '%(kind)s opened: %(p)s points, %(c)s curves, %(s)s surfaces, '
                '%(v)s volumes; %(n)d nodes, %(e)d elements.') % {
                    'kind': result.get('kind', ''), 'p': counts.get('0', 0),
                    'c': counts.get('1', 0), 's': counts.get('2', 0),
                    'v': counts.get('3', 0), 'n': result.get('nodes', 0),
                    'e': result.get('elements', 0)}
            angle = (classified.get('args') or {}).get('angle')
            if classified.get('after') and angle is not None:
                text += ' ' + self.tr(
                    'Counted after the reclassification at %g deg.') % angle
            # DP-9167: a .geo was sent to a step that refuses it
            path = str(result.get('path') or '').lower().removesuffix('.gz')
            told = (NEVER_IN_THE_RUN
                    if path and not path.endswith(_GEOMETRY_STEP)
                    else NOT_IN_THE_RUN)
            self._say(text + ' ' + self.tr(told))
        else:
            self._say(self.tr('Done: %s surfaces, %s volumes.')
                      % (after.get('2', 0), after.get('3', 0)))
        self.opened.emit(result)
        self._followModel()

    def showFailure(self, message: str) -> None:
        """What follows a refused action, from a click or a route."""
        self._say(message)
        self._followModel()

    def _followModel(self) -> None:
        """DP-8589. Also a file that failed half way changed the model."""
        if self._entityPanel is not None:
            self._entityPanel.followModel()


class GmshImportApi:
    """What the Import panel shows, for the local API.

    ``core/facade/plan48/ag_gmsh_routes.py`` calls it; it reads on the GUI
    thread. The buttons' actions are routes of their own on the project's
    Gmsh session (``gmsh.model.*``).
    """

    def __init__(self, panel):
        self._panel = panel

    def state(self) -> dict:
        from foammesh.core.facade.plan48.ag_gmsh_routes import on_gui

        def read():
            panel = self._panel
            return {'status': panel.status(), 'mode': panel.mode(),
                    'path': panel.path(),
                    'reclassify': panel.reclassifyValues(),
                    'time_limit': panel.timeLimit(), 'busy': panel.busy()}
        return on_gui(read)

    def finished(self, what: str, result) -> None:
        """A route ran an action of this panel: show what a click shows."""
        from foammesh.core.facade.plan48.ag_gmsh_routes import on_gui
        on_gui(self._panel.showOutcome, what, result)

    def failed(self, message: str) -> None:
        from foammesh.core.facade.plan48.ag_gmsh_routes import on_gui
        on_gui(self._panel.showFailure, str(message))
