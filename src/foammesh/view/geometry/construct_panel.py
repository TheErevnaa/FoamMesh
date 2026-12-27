"""Geometry > Construct (Plan 42 SG21, D6).

Combine the solids that were imported, make primitives, and move things, on
the Gmsh OpenCASCADE kernel, before the engine is chosen.  The result is
written as STEP and brought in through the shared import, so snappyHexMesh and
Gmsh both mesh a constructed part.

* The table lists the solid models of the case and the shapes made here.  The
  *Object* and *Tool* columns are what the next operation acts on.
* **Kind** (Boolean, Primitive, Transform) and **Operation** choose the step;
  the fields below are made from the Plan 41 catalogue, so a number may be an
  expression over the parameters of the Gmsh route.  A length is typed in the
  project's unit, which stands beside it; the kernel is given metres.
* **Apply** runs the step; **Add to the case** writes the STEP and imports it.

The work runs on a worker thread; the panel only shows what it reports.  A
mesh (STL) cannot be combined and is listed as such.
"""
from __future__ import annotations

import threading
import weakref
from pathlib import Path

from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QFormLayout, QHBoxLayout, QHeaderView,
    QLabel,
    QLineEdit, QListWidget, QPushButton, QTableWidget, QTableWidgetItem,
    QVBoxLayout, QWidget)

from foammesh.core import display_unit
from foammesh.core.geometry import construct as core
from foammesh.core.gmsh import geometry_build as gb
from foammesh.view.widgets.table_filling import filling
from foammesh.view.workflow_controls.length_box import (
    LengthExpressionEdit, length_expression_cell, model_text)

KINDS = (('a', 'Boolean'), ('b', 'Primitive'), ('c', 'Transform'))
_OBJECT, _TOOL = 1, 2


#: Lengths in metres a primitive's form starts with.
_START_SIZES = {
    'box': {'dx': 0.1, 'dy': 0.1, 'dz': 0.1},
    'wedge': {'dx': 0.1, 'dy': 0.1, 'dz': 0.1},
    'sphere': {'r': 0.05},
    'cylinder': {'dz': 0.1, 'r': 0.05},
    'cone': {'dz': 0.1, 'r1': 0.05, 'r2': 0.02},
    'torus': {'r1': 0.1, 'r2': 0.02},
}


def _metres(widget) -> str:
    """The length typed in *widget* in metres: a number stays a number."""
    model = widget.modelText()
    if not model.startswith('('):
        return model
    try:
        float(widget.text())
    except ValueError:
        return model                    # an expression
    return model_text(widget.text())


class _Bridge(QObject):
    done = Signal(object)
    failed = Signal(str)


class ConstructPanel(QWidget):
    """The table of shapes, the operation form, and the buttons."""

    #: (STEP path, geometry ids of the sources it was made from)
    resultReady = Signal(str, list)
    #: DP-7075. Add to the case was pressed (True) or is over (False): the
    #: Geometry page says the list is being updated until the import is in.
    adding = Signal(bool)

    def __init__(self, entries_provider, work_dir_provider, session_provider=None,
                 parent=None):
        super().__init__(parent)
        self._entries = entries_provider
        self._workDir = work_dir_provider
        self._sessionProvider = session_provider
        self._construction = None
        self._sources: dict = {}        # label -> entry (solid models)
        self._loaded: dict = {}         # label -> entry, already on the session
        self._worker = None
        self._fields: dict = {}
        self._exports = 0
        self._adding = False
        #: DP-8656. Why the case would not take the result now, or ''.
        self.whyNotAdded = lambda: ''
        self._bridge = _Bridge(self)
        self._bridge.done.connect(self._onDone)
        self._bridge.failed.connect(self._onFailed)
        self.setObjectName('geometryConstructPanel')
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)

        self._table = QTableWidget(0, 3, self)
        self._table.setObjectName('constructShapes')
        self._table.setAccessibleName(self.tr('Shapes to construct from'))
        self._table.setHorizontalHeaderLabels(
            [self.tr('Shape'), self.tr('Object'), self.tr('Tool')])
        self._table.verticalHeader().setVisible(False)
        # DP-6616 (dialog review 2026-12-04). The columns stopped at 400 of
        # 544 px and the table stood 350 px tall for one shape. The shape
        # name takes the free width, the two tick columns their content,
        # and the height follows the number of shapes (``_fitTable``).
        header = self._table.horizontalHeader()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(_OBJECT, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(_TOOL, QHeaderView.ResizeMode.ResizeToContents)
        self._table.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        layout.addWidget(self._table)

        pick = QHBoxLayout()
        self._kind = QComboBox(self)
        self._kind.setObjectName('constructKind')
        self._kind.setAccessibleName(self.tr('Kind of operation'))
        for phase, title in KINDS:
            self._kind.addItem(self.tr(title), phase)
        self._operation = QComboBox(self)
        self._operation.setObjectName('constructOperation')
        self._operation.setAccessibleName(self.tr('Operation'))
        pick.addWidget(self._kind)
        pick.addWidget(self._operation, 1)
        layout.addLayout(pick)
        self._kind.currentIndexChanged.connect(self._fillOperations)
        self._operation.currentIndexChanged.connect(self._fillForm)

        self._form = QFormLayout()
        host = QWidget(self)
        host.setLayout(self._form)
        layout.addWidget(host)

        # DP-6616. Both options sit above the buttons they change, their
        # boxes on the left like every other check box in the app.
        self._remove = QCheckBox(
            self.tr('Remove the imported geometries it was made from'), self)
        self._remove.setObjectName('constructRemoveSources')
        self._remove.setChecked(True)
        layout.addWidget(self._remove)

        buttons = QHBoxLayout()
        self._apply = QPushButton(self.tr('Apply'), self)
        self._apply.setObjectName('constructApply')
        self._apply.clicked.connect(self.apply)
        self._add = QPushButton(self.tr('Add to the case'), self)
        self._add.setObjectName('constructAdd')
        self._add.setToolTip(self.tr(
            'Write what is left as a STEP file and import it like any other '
            'geometry'))
        self._add.clicked.connect(self.addToCase)
        self._reset = QPushButton(self.tr('Start over'), self)
        self._reset.setObjectName('constructReset')
        self._reset.clicked.connect(self.startOver)
        for button in (self._apply, self._add, self._reset):
            buttons.addWidget(button)
        layout.addLayout(buttons)

        # DP-6616. The box under the buttons had no label; it lists what was
        # done, so it says "Result" and stays hidden until there is one.
        self._resultLabel = QLabel(self.tr('Result'), self)
        self._resultLabel.setObjectName('constructResultLabel')
        layout.addWidget(self._resultLabel)
        self._steps = QListWidget(self)
        self._steps.setObjectName('constructSteps')
        self._steps.setAccessibleName(self.tr('Result: steps so far'))
        self._steps.setMaximumHeight(90)
        self._resultLabel.setBuddy(self._steps)
        layout.addWidget(self._steps)
        self._showResult()
        self._warning = QLabel('', self)
        self._warning.setObjectName('constructNamesWarning')
        self._warning.setWordWrap(True)
        layout.addWidget(self._warning)
        self._status = QLabel('', self)
        self._status.setObjectName('constructStatus')
        self._status.setWordWrap(True)
        layout.addWidget(self._status)
        self._fillOperations()
        self.refresh()

    # -- the table ----------------------------------------------------------- #

    def refresh(self) -> None:
        """Read the case's solid models again and redraw the table."""
        ticked = self._ticked()
        self._sources = {}
        self._meshes = []
        for entry in self._entries():
            name = entry.get('name') or entry.get('geometry_id')
            if entry.get('cad_artifact') and core.is_solid_source(
                    entry['cad_artifact']):
                self._sources[str(name)] = entry
            else:
                self._meshes.append(str(name))
        made = self._made()
        rows = ([(n, True) for n in self._sources if n not in self._loaded
                 ] + [(n, True) for n in made]
                + [(n, False) for n in self._meshes])
        with filling(self._table):
            self._table.setRowCount(len(rows))
            for row, (name, usable) in enumerate(rows):
                item = QTableWidgetItem(name if usable else
                                        self.tr('%s (a mesh: cannot be combined)')
                                        % name)
                item.setFlags(Qt.ItemFlag.ItemIsEnabled)
                item.setData(Qt.ItemDataRole.UserRole, name)
                item.setData(Qt.ItemDataRole.UserRole + 1, usable)
                self._table.setItem(row, 0, item)
                for column in (_OBJECT, _TOOL):
                    cell = QTableWidgetItem()
                    flags = Qt.ItemFlag.ItemIsEnabled
                    if usable:
                        flags |= Qt.ItemFlag.ItemIsUserCheckable
                    cell.setFlags(flags)
                    cell.setCheckState(
                        Qt.CheckState.Checked
                        if (name, column) in ticked and usable
                        else Qt.CheckState.Unchecked)
                    self._table.setItem(row, column, cell)
        self._fitTable()
        risky = core.names_at_risk(self._sources.values())
        self._warning.setText(
            self.tr('Surface names typed on %s are not kept: the constructed '
                    'part is written as STEP, which holds no face names.')
            % ', '.join(str(n) for n in risky) if risky else '')

    #: DP-6616. Rows the table shows without scrolling: about six, up to ten.
    MIN_ROWS, MAX_ROWS = 6, 10

    def _fitTable(self) -> None:
        """Size the table to the shapes: six rows (~180 px), at most ten."""
        rows = max(self.MIN_ROWS, min(self._table.rowCount(), self.MAX_ROWS))
        pitch = (self._table.rowHeight(0) if self._table.rowCount()
                 else self._table.verticalHeader().defaultSectionSize())
        height = (self._table.horizontalHeader().sizeHint().height()
                  + rows * pitch + 2 * self._table.frameWidth())
        self._table.setFixedHeight(height)

    def _showResult(self) -> None:
        shown = self._steps.count() > 0
        self._resultLabel.setVisible(shown)
        self._steps.setVisible(shown)

    def _made(self) -> list:
        c = self._construction
        if c is None:
            return []
        return list(c.labels())

    def _ticked(self) -> set:
        out = set()
        for row in range(self._table.rowCount()):
            name = self._table.item(row, 0).data(Qt.ItemDataRole.UserRole)
            if not self._table.item(row, 0).data(
                    Qt.ItemDataRole.UserRole + 1):
                continue
            for column in (_OBJECT, _TOOL):
                cell = self._table.item(row, column)
                if cell is not None and cell.checkState() == \
                        Qt.CheckState.Checked:
                    out.add((name, column))
        return out

    def shapes(self) -> list:
        return [self._table.item(r, 0).data(Qt.ItemDataRole.UserRole)
                for r in range(self._table.rowCount())]

    def tick(self, name: str, role: str, on: bool = True) -> None:
        column = _OBJECT if role == 'object' else _TOOL
        for row in range(self._table.rowCount()):
            if self._table.item(row, 0).data(Qt.ItemDataRole.UserRole) == name:
                self._table.item(row, column).setCheckState(
                    Qt.CheckState.Checked if on else Qt.CheckState.Unchecked)
                return
        raise KeyError(name)

    def _chosen(self, column) -> list:
        return [n for n, c in sorted(self._ticked()) if c == column]

    # -- the form ------------------------------------------------------------ #

    def kind(self) -> str:
        return self._kind.currentData()

    def selectOperation(self, op_id: str) -> None:
        phase = core.operation_phase(op_id)
        self._kind.setCurrentIndex(self._kind.findData(phase))
        self._operation.setCurrentIndex(self._operation.findData(op_id))

    def operationId(self) -> str:
        return self._operation.currentData()

    def _fillOperations(self) -> None:
        self._operation.blockSignals(True)
        self._operation.clear()
        for op_id in core.PHASES[self.kind()]:
            self._operation.addItem(self.tr(gb.operation(op_id).title), op_id)
        self._operation.blockSignals(False)
        self._fillForm()

    def _fillForm(self) -> None:
        # DP-9165: the refusal of the shape before does not stay under this one
        if getattr(self, '_status', None) is not None and not self.busy():
            self._say('')
        while self._form.rowCount():
            self._form.removeRow(0)
        self._fields = {}
        op_id = self.operationId()
        if not op_id:
            return
        for spec in core.operation_fields(op_id):
            if spec.kind == gb.BOOLEAN:
                widget = QCheckBox(self)
                widget.setChecked(bool(spec.default))
            else:
                # DP-7962. A length is in the project's unit, its unit beside
                # it, as in the Gmsh builder; 200 in a millimetre project
                # made a solid of 200 m.
                widget = (LengthExpressionEdit(self) if spec.length
                          else QLineEdit(self))
                default = spec.default
                if not default:  # DP-9165: a solid starts with a size
                    default = _START_SIZES.get(op_id, {}).get(spec.name, default)
                text = '' if default in (None, '') else (
                    ('%g' % default) if isinstance(default, float)
                    else str(default))
                if spec.length:
                    widget.setModelText(text)
                else:
                    widget.setText(text)
            widget.setObjectName('constructField_' + spec.name)
            widget.setAccessibleName(spec.title)
            self._fields[spec.name] = widget
            self._form.addRow(self.tr(spec.title),
                              length_expression_cell(widget, self)
                              if spec.length else widget)
        phase = core.operation_phase(op_id)
        if phase in ('a', 'c'):
            text = (self.tr('Keep the tools') if phase == 'a'
                    else self.tr('Keep the original (make a copy)'))
            # DP-6616. The box carries its own text, box on the left.
            box = QCheckBox(text, self)
            box.setObjectName('constructKeep')
            box.setAccessibleName(text)
            self._fields['_keep'] = box
            self._form.addRow(box)

    def values(self) -> dict:
        """The form as the kernel takes it: every length in metres."""
        out = {}
        for name, widget in self._fields.items():
            if name == '_keep':
                continue
            if isinstance(widget, QCheckBox):
                out[name] = widget.isChecked()
            elif isinstance(widget, LengthExpressionEdit):
                out[name] = _metres(widget)
            else:
                out[name] = widget.text()
        return out

    def setValue(self, name: str, value) -> None:
        """Fill one field; a length is given in metres."""
        widget = self._fields[name]
        if isinstance(widget, QCheckBox):
            widget.setChecked(bool(value))
        elif isinstance(widget, LengthExpressionEdit):
            widget.setModelText(str(value))
        else:
            widget.setText(str(value))

    def setKeep(self, on: bool) -> None:
        self._fields['_keep'].setChecked(on)

    def _keep(self) -> bool:
        box = self._fields.get('_keep')
        return bool(box is not None and box.isChecked())

    # -- running ------------------------------------------------------------- #

    def busy(self) -> bool:
        return self._adding or (
            self._worker is not None and self._worker.is_alive())

    def isAdding(self) -> bool:
        """DP-7075. Add to the case is writing or importing the result."""
        return self._adding

    def setAdding(self, on: bool) -> None:
        """DP-7075. From Add to the case until the import is in the case.

        The STEP is written on a worker thread and then imported like any
        file; until the import and the removal of the sources are done the
        Geometry list still holds the old bodies. MEASURED on ERE-2
        (1.1.15): 3 s after Add to the case the list showed duct and sphere,
        12 s after it showed the one fused body. The buttons are shut and
        the page says the work is going on, so the stale rows are never
        taken for the result.
        """
        on = bool(on)
        if on == self._adding:
            return
        self._adding = on
        for button in (self._apply, self._add, self._reset):
            button.setEnabled(not on)
        self.adding.emit(on)

    def status(self) -> str:
        return self._status.text()

    def steps(self) -> list:
        return [self._steps.item(i).text() for i in range(self._steps.count())]

    def _say(self, text: str) -> None:
        text = display_unit.in_text(text)
        self._status.setText(text)

    def _construct(self):
        if self._construction is None:
            work = Path(self._workDir())
            provider = self._sessionProvider or (
                lambda: core.default_session(work / 'session'))
            self._construction = core.Construction(provider)
        return self._construction

    def apply(self) -> None:
        if self.busy():
            return
        op_id = self.operationId()
        objects, tools = self._chosen(_OBJECT), self._chosen(_TOOL)
        values, keep = self.values(), self._keep()
        self._say(self.tr('Working…'))
        self._start(lambda: self._do(op_id, objects, tools, values, keep))

    def _start(self, job) -> None:
        def work():
            try:
                self._bridge.done.emit(job())
            except Exception as error:                     # noqa: BLE001
                self._bridge.failed.emit(str(error) or error.__class__.__name__)

        self._worker = threading.Thread(target=work, name='geometry-construct',
                                        daemon=True)
        self._worker.start()

    def _bring_in(self, construction, names) -> list:
        """Import the sources named, as they are first used."""
        mapped = []
        for name in names:
            entry = self._sources.get(name)
            if entry is None or name in self._loaded:
                mapped.append(name)
                continue
            label = construction.add_source(name, entry['cad_artifact'])
            self._loaded[name] = entry
            mapped.append(label)
        return mapped

    def _do(self, op_id, objects, tools, values, keep):
        construction = self._construct()
        phase = core.operation_phase(op_id)
        if phase == 'a':
            objects = self._bring_in(construction, objects)
            tools = self._bring_in(construction, tools)
            label = construction.boolean(op_id, objects, tools,
                                         keep_tools=keep)
            return ('%s: %s' % (gb.operation(op_id).title, label))
        if phase == 'b':
            label = construction.primitive(op_id, values)
            return ('%s: %s' % (gb.operation(op_id).title, label))
        names = self._bring_in(construction, objects)
        done = construction.transform(op_id, names, values, copy=keep)
        return ('%s: %s' % (gb.operation(op_id).title, ', '.join(done)))

    def _onDone(self, result) -> None:
        self._worker = None
        if isinstance(result, dict):                       # an export
            sources = [self._loaded[n].get('geometry_id')
                       for n in self._loaded]
            self._say(self.tr('Written as %s; importing it.')
                      % Path(result['path']).name)
            self.resultReady.emit(
                result['path'],
                [s for s in sources if s] if self._remove.isChecked() else [])
            return
        self._steps.addItem(str(result))
        self._showResult()
        self._say(str(result))
        self.refresh()

    def _onFailed(self, message: str) -> None:
        self._worker = None
        self.setAdding(False)
        self._say(message)

    def addToCase(self) -> None:
        if self.busy():
            return
        construction = self._construction
        if construction is None or not construction.labels():
            self._say(self.tr('Nothing has been constructed yet.'))
            return
        locked = self.whyNotAdded()
        if locked:                       # before the STEP file is written
            self._say(locked)
            return
        self._exports += 1
        path = Path(self._workDir()) / ('constructed_%d.step' % self._exports)
        self._say(self.tr('Writing the STEP file…'))
        self.setAdding(True)
        self._start(lambda: construction.export(path))

    def startOver(self) -> None:
        if self.busy():
            return
        self._startOver()

    def _startOver(self) -> None:
        construction, self._construction = self._construction, None
        self._loaded = {}
        self._steps.clear()
        self._showResult()
        if construction is not None:
            construction.close()
        self._say(self.tr('Started over.'))
        self.refresh()

    def closeSession(self) -> None:
        construction, self._construction = self._construction, None
        if construction is not None:
            construction.close()


class ConstructDialog(QDialog):
    """Geometry > Build solid… (was Construct), in a window of its own.

    Plan 54 W2/W4. On a Gmsh case the window also carries the Gmsh session
    builder (points, curves, extrusions and booleans on the model Gmsh
    holds), as a section under the solids; it is not there on snappyHexMesh.
    """

    def __init__(self, panel: ConstructPanel, parent=None):
        super().__init__(parent)
        self.setObjectName('geometryConstructDialog')
        self.setWindowTitle(self.tr('Build solid'))
        self.setModal(False)
        self.panel = panel
        panel.setParent(self)
        layout = QVBoxLayout(self)
        layout.addWidget(panel)
        # DP-6616. About 480 px tall: the table is six rows, not 350 px.
        self.resize(560, 480)
        from foammesh.view.gmsh_workflow import geometry_sections as sections

        sections.host(sections.BUILD, self._attachGmshBuilder, self)

    def _attachGmshBuilder(self, section) -> None:
        """Show the Gmsh session builder under the solids (Gmsh cases)."""
        self.layout().addWidget(section)
        section.setVisible(True)

    def keyPressEvent(self, event) -> None:
        """DP-8363. Enter in a field takes what was typed; it pressed Apply,
        so a box was made before its other lengths were given."""
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            event.accept()
            return
        super().keyPressEvent(event)

    def resizeEvent(self, event) -> None:
        """DP-8072. "Build geometry" unfolded makes the open window as tall
        as its contents: past the screen, with Build and Remove last command
        below it. A window is fitted to the screen as it is shown, so it is
        asked again when its contents, not the person, made it taller."""
        super().resizeEvent(event)
        if (self.isVisible() and self.height() > event.oldSize().height()
                and self.height() <= self.minimumHeight()):
            from foammesh.view.theming.fit_screen import fit

            one = weakref.ref(self)
            QTimer.singleShot(0, self, lambda: one() and fit(one()))

    def gmshBuilderSection(self):
        """The Gmsh session builder section shown here, or ``None``."""
        from foammesh.view.gmsh_workflow import geometry_sections as sections

        section = sections.section(sections.BUILD)
        return section if (section is not None
                           and self.isAncestorOf(section)) else None
