"""Build geometry on the Gmsh model (Plan 41 GN3).

Gmsh's Geometry > Elementary entities > Add and Transform, with every entity
field picked in the viewport rather than typed as a tag:

* **Parameters**: named values (``R = 25``); any number field takes an
  expression that names them (``2*R + 1``).
* **Operation**: a group (Points, Curves, Surfaces and volumes, Primitives,
  Transform, Extrude, Boolean, Delete, Presets) and one operation in it; the
  form below is made from :mod:`foammesh.core.gmsh.geometry_build`.
* An entity field has **Pick** (it starts the viewport pick on the shared
  entity panel, with the filter of that field), the chips of what was picked,
  and Clear.  **Use last result** fills a loop field from the loop just made.
* **Build** runs the operation on the session, redraws the model, and lists
  the step.  A refusal says why and changes nothing.
* **Geometry kernel** (Plan 48 GM5): OpenCASCADE (default) or Built-in, chosen
  per project.  An operation the chosen kernel does not have stays in the list,
  greyed, with the reason as its tool tip.  Changing the kernel after
  something was built asks first, because Gmsh cannot mix the two.
* **Remove last command** takes back the last built step: the session empties
  the model and runs the rest of its history again.
* **Patch roles** (Plan 48 WG, DP-4215): a 2D-case or wedge preset says which
  of the groups it made are the front and back faces of the one-cell-thick
  mesh. They are listed here with the category each publishes as (``empty``,
  ``wedge``, or another the person chooses), and follow a rename made in the
  physical-group table. The publisher writes those types and refuses a mesh
  that is not a planar pair one cell thick.

The session work runs on a worker thread; the panel only shows what it reports.
"""
from __future__ import annotations

import threading
from functools import partial

from PySide6.QtCore import QCoreApplication, QObject, Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QFormLayout, QHBoxLayout, QLabel, QLineEdit,
    QListWidget, QMessageBox, QPushButton, QTableWidget, QTableWidgetItem,
    QVBoxLayout, QWidget,
)

from foammesh.core import display_unit
from foammesh.core.facade.plan48 import pa3_routes
from foammesh.core.gmsh import checkpoints
from foammesh.core.gmsh import geometry_build as gb
from foammesh.core.gmsh import layer_preview
from foammesh.core.naming import humanise_option
from foammesh.core.gmsh import session_entities as entities
from foammesh.support.weak_slot import weak_slot
from foammesh.view.case_change import AsBuilt
from foammesh.view.combo_items import set_item_enabled
from foammesh.view.gmsh_workflow.entity_panel import SOLIDS
from foammesh.view.gmsh_workflow.prepare_first import when_prepared
from foammesh.view.workflow_controls.length_box import (
    LengthExpressionEdit, LengthListEdit, format_model_units,
    length_expression_cell,
)
from foammesh.view.widgets.answer_label import AnswerLabel
from widgets.typed_number import NumberEdit

#: The form fields that say how long an extrusion is.
_DISTANCES = ('distance', 'thickness', 'dz', 'dx', 'dy')
#: DP-8480. The kinds of step after which a number may be another entity's.
_RENUMBERS = ('fillet', 'chamfer', 'defeature', 'boolean', 'delete', 'heal',
              'to_nurbs', 'split_curve', 'farfield')
_FILTER = {0: 'Points', 1: 'Curves', 2: 'Surfaces', 3: 'Volumes'}


def _length_words(value) -> list:
    """The items of a stored length list (``'0.1, 0.2'``, a list or one
    number), split the way the builder's ``_floats`` splits them."""
    if value is None or value == '':
        return []
    if isinstance(value, (int, float)):
        return [value]
    if isinstance(value, str):
        return [word for word in value.replace(';', ',').replace(' ', ',')
                .split(',') if word]
    return list(value)


def _set_length_list(widget, value) -> None:
    """DP-6549. Show a model-unit length list in the display unit; a list
    that is not all numbers is shown as it is, for the builder to refuse."""
    try:
        widget.setModelValues([float(word) for word in _length_words(value)])
    except (TypeError, ValueError):
        widget.setText('' if value is None else str(value))


def _length_list_model_text(widget) -> str:
    """DP-6549. The typed list in model units, comma-separated; a text that
    is not all numbers goes as typed, and the builder says what is wrong."""
    try:
        values = widget.modelValues()
    except ValueError:
        return widget.text()
    return ', '.join(format_model_units(v) for v in values)


class _Bridge(QObject):
    done = Signal(object)
    failed = Signal(str)
    removed = Signal(object)
    previewed = Signal(object)
    rolesFound = Signal(object)
    #: The model is put back after a Cancel: '' or what is wrong.
    recovered = Signal(str)


def typed_entities(text: str, dim=None, directed: bool = False) -> list:
    """[dimension, tag] pairs from a typed list (DP-6165). A minus is kept
    where it is a direction (*directed*), else refused (DP-8454).

    ``1, 2`` where the field has one dimension; ``2:5, 3:1`` (dimension:tag)
    or ``S5, V1``, as the lists of the page write them (DP-8810), always, and
    the only forms where the field takes any dimension.
    """
    tr = QCoreApplication.translate
    out = []
    for part in text.replace(',', ' ').split():
        given, tag = entities.typed_entity(part)
        try:
            tag = int(tag)
            given = int(given) if given else None
        except ValueError:
            raise ValueError(tr('GmshGeometryBuildPanel',
                                'tags are whole numbers: %s') % text)
        if given is None and dim is None:
            raise ValueError(tr(
                'GmshGeometryBuildPanel',
                'this field takes points, curves, surfaces or volumes: '
                'type S5, V1, or dimension:tag, as 2:5, 3:1'))
        if given is not None and dim is not None and given != int(dim):
            raise ValueError(tr(
                'GmshGeometryBuildPanel',
                'this field takes dimension %d only: %s') % (int(dim), part))
        if given is not None and not 0 <= given <= 3:
            raise ValueError(tr('GmshGeometryBuildPanel',
                                'a dimension is 0, 1, 2 or 3: %s') % part)
        reason = gb.number_refusal(tag, directed)
        if reason:
            raise ValueError(reason)
        out.append((int(dim) if given is None else given, tag))
    return out


class _EntityField(QWidget):
    """Pick / chips / Clear for one entity-list field."""

    pickRequested = Signal(object)          # this field

    def __init__(self, spec, parent=None, directed=False):
        super().__init__(parent)
        self.spec = spec
        self._directed = directed               # a minus is a direction
        self.value: tuple = ()
        self._held: dict = {}                   # model -> what was picked on it
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        self._button = QPushButton(self.tr('Pick'), self)
        self._button.setObjectName('gmshBuildPick_' + spec.name)
        self._button.setAccessibleName(
            self.tr('Pick %s in the viewport') % spec.title)
        self._button.clicked.connect(lambda: self.pickRequested.emit(self))
        self._chips = QLabel(self.tr('nothing picked'), self)
        self._chips.setObjectName('gmshBuildChips_' + spec.name)
        self._chips.setWordWrap(True)
        self._clear = QPushButton(self.tr('Clear'), self)
        self._clear.setObjectName('gmshBuildClear_' + spec.name)
        self._clear.clicked.connect(lambda: self.set(()))
        # DP-6165. Tags can be typed as well as picked.
        self._typed = QLineEdit(self)
        self._typed.setObjectName('gmshBuildTyped_' + spec.name)
        # A field that takes any dimension needs it typed with each tag.
        self._typed.setPlaceholderText(
            self.tr('or type tags: 1, 2') if spec.dim is not None
            else self.tr('or type tags: S5, V1 or 2:5, 3:1'))
        self._typed.setAccessibleName(self.tr('Type %s tags') % spec.title)
        self._typed.setMinimumWidth(0)
        self._typed.editingFinished.connect(self._fromTyped)
        row.addWidget(self._button)
        row.addWidget(self._chips, 1)
        row.addWidget(self._typed)
        row.addWidget(self._clear)

    def _fromTyped(self) -> str:
        """Take what is typed; why it was not taken, or ``''``."""
        text = self._typed.text().strip()
        if not text:
            return ''
        try:
            picked = typed_entities(text, self.spec.dim, self._directed)
        except ValueError as error:
            self._chips.setText(display_unit.in_text(error))
            return display_unit.in_text(error)
        self.set(picked)
        self._typed.clear()
        return ''

    def set(self, picked) -> None:
        self.value = tuple(tuple(e) for e in picked)
        self._chips.setText(
            ' '.join(entities.chip_text(e) for e in self.value)
            or self.tr('nothing picked'))

    def followModel(self, before, now, made) -> None:   # noqa: N802
        """DP-8480. The picks were of the model *before*. On the one there is
        *now* only what the step *made* is known; a model that comes back
        (Remove last command) brings its picks back."""
        self._held[before] = self.value
        self.set(self._held.get(now)
                 or [e for e in self.value if (e[0], abs(e[1])) in made])

    def filterName(self):
        return _FILTER.get(self.spec.dim)


class _FirstHeight(LengthExpressionEdit):
    """The first layer's height: a length as the distance is, or a bare part
    of the whole while no distance is typed (DP-7328)."""

    isPart = False

    def setPart(self, part: bool) -> None:              # noqa: N802
        self.isPart = part
        self.unit_label.setVisible(not part)

    def modelText(self) -> str:                         # noqa: N802
        return self.text() if self.isPart else super().modelText()

    def _reword(self) -> None:
        if self.isPart:                 # a part has no unit to follow
            self._unit = display_unit.current()
            self._given = self._typed = None
        else:
            super()._reword()


class GmshGeometryBuildPanel(QWidget):
    """Parameters, an operation form, Build, and the list of steps."""

    built = Signal(object)
    removedLast = Signal(object)
    kernelChanged = Signal(str)
    #: Plan 48 GM6. The line segments ``[[p0, p1], ...]`` of the last sweep
    #: preview (the arrow or axis and the layer boundaries); the viewport
    #: draws them before anything is built.
    sweepPreview = Signal(object)

    def __init__(self, controller_provider, entity_panel=None, parent=None,
                 client=None):
        super().__init__(parent)
        #: DP-8343. What prepares an import that waits, and that it does.
        self._client, self._preparing = client, False
        self._provider = controller_provider
        self._entityPanel = entity_panel
        if entity_panel is not None and hasattr(entity_panel, 'groupsChanged'):
            # DP-5725: a rename in the group table renames the declared role
            # and the built surface the run names
            entity_panel.groupsChanged.connect(self.refreshRoles)
        self._controller = None
        self._worker = None
        self._fields: dict = {}
        self._target = None
        self._lastLoop = self._pickedOn = None
        self._bridge = _Bridge(self)
        self._bridge.done.connect(self._onDone)
        self._bridge.failed.connect(self._onFailed)
        self._bridge.removed.connect(self._onRemoved)
        self._bridge.previewed.connect(self._onPreviewed)
        self._bridge.rolesFound.connect(self.showRoles)
        self._bridge.recovered.connect(self._onRecovered)
        self.setObjectName('gmshGeometryBuildPanel')
        if entity_panel is not None:
            entity_panel.pickAccepted.connect(self._onPicked)
            refused = getattr(entity_panel, 'pickRefused', None)
            if refused is not None:
                refused.connect(self._onPickRefused)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)

        # parameters ---------------------------------------------------- #
        layout.addWidget(QLabel(self.tr('Parameters'), self))
        row = QHBoxLayout()
        self._pname = QLineEdit(self)
        self._pname.setObjectName('gmshBuildParamName')
        self._pname.setPlaceholderText(self.tr('Name, for example R'))
        self._pname.setAccessibleName(self.tr('Parameter name'))
        self._pvalue = QLineEdit(self)
        self._pvalue.setObjectName('gmshBuildParamValue')
        self._pvalue.setPlaceholderText(self.tr('Value or expression'))
        self._pvalue.setAccessibleName(self.tr('Parameter value'))
        self._plabel = QLineEdit(self)
        self._plabel.setObjectName('gmshBuildParamLabel')
        self._plabel.setPlaceholderText(self.tr('Label (optional)'))
        self._plabel.setAccessibleName(self.tr('Parameter label'))
        self._ppath = QLineEdit(self)
        self._ppath.setObjectName('gmshBuildParamPath')
        self._ppath.setPlaceholderText(self.tr('Path (optional)'))
        self._ppath.setAccessibleName(self.tr('Parameter path'))
        self._padd = QPushButton(self.tr('Set parameter'), self)
        self._padd.setObjectName('gmshBuildParamSet')
        self._padd.clicked.connect(self.setParameter)
        for widget in (self._pname, self._pvalue, self._plabel, self._ppath,
                       self._padd):
            row.addWidget(widget)
        layout.addLayout(row)
        self._ptable = QTableWidget(0, 3, self)
        self._ptable.setObjectName('gmshBuildParams')
        self._ptable.setAccessibleName(self.tr('Parameters'))
        self._ptable.setHorizontalHeaderLabels(
            [self.tr('Name'), self.tr('Expression'), self.tr('Value')])
        self._ptable.setMaximumHeight(110)
        layout.addWidget(self._ptable)

        # the geometry kernel (GM5) ------------------------------------- #
        kernels = QHBoxLayout()
        kernels.addWidget(QLabel(self.tr('Geometry kernel'), self))
        self._kernel = QComboBox(self)
        self._kernel.setObjectName('gmshBuildKernel')
        self._kernel.setAccessibleName(self.tr('Geometry kernel'))
        self._kernel.setToolTip(self.tr(
            'OpenCASCADE builds solids and Booleans; the built-in kernel '
            'builds from points, lines and extrusions. Gmsh cannot mix them '
            'in one model.'))
        for kernel in gb.KERNELS:
            self._kernel.addItem(self.tr(gb.KERNEL_TITLES[kernel]), kernel)
        self._kernel.currentIndexChanged.connect(self._onKernelPicked)
        kernels.addWidget(self._kernel, 1)
        layout.addLayout(kernels)

        # the operation ------------------------------------------------- #
        pick = QHBoxLayout()
        self._group = QComboBox(self)
        self._group.setObjectName('gmshBuildGroup')
        self._group.setAccessibleName(self.tr('Kind of operation'))
        for group in gb.GROUPS:
            if group != 'Parameter':
                self._group.addItem(self.tr(group), group)
        self._operation = QComboBox(self)
        self._operation.setObjectName('gmshBuildOperation')
        self._operation.setAccessibleName(self.tr('Operation'))
        pick.addWidget(self._group)
        pick.addWidget(self._operation, 1)
        layout.addLayout(pick)
        self._group.currentIndexChanged.connect(self._fillOperations)
        self._operation.currentIndexChanged.connect(self._fillForm)
        self._form = QFormLayout()
        self._formHost = QWidget(self)
        self._formHost.setLayout(self._form)
        layout.addWidget(self._formHost)

        # Plan 48 GM6: the layer table of an extrusion and its preview --- #
        self._layers = QWidget(self)
        self._layers.setObjectName('gmshBuildLayerTable')
        box = QFormLayout(self._layers)
        box.setContentsMargins(0, 0, 0, 0)
        grading = QHBoxLayout()
        self._grading = QComboBox(self._layers)
        self._grading.setObjectName('gmshBuildGrading')
        self._grading.setAccessibleName(self.tr('Layer grading'))
        for key, title in layer_preview.GRADINGS:
            self._grading.addItem(self.tr(title), key)
        self._gradeLayers = NumberEdit('5', self._layers, empty_ok=True)
        self._gradeLayers.setObjectName('gmshBuildGradeLayers')
        self._gradeLayers.setAccessibleName(self.tr('Number of layers'))
        self._gradeRatio = NumberEdit('1.2', self._layers, empty_ok=True)
        self._gradeRatio.setObjectName('gmshBuildGradeRatio')
        self._gradeRatio.setAccessibleName(self.tr('Growth ratio'))
        self._gradeFirst = _FirstHeight(self._layers)
        self._gradeFirst.setObjectName('gmshBuildGradeFirst')
        self._gradeFirst.setAccessibleName(self.tr('First layer thickness'))
        self._gradeFirst.setPlaceholderText(self.tr('first height'))
        self._makeTable = QPushButton(self.tr('Make table'), self._layers)
        self._makeTable.setObjectName('gmshBuildMakeTable')
        self._makeTable.clicked.connect(self.makeLayerTable)
        for widget in (self._grading, self._gradeLayers, self._gradeRatio,
                       length_expression_cell(self._gradeFirst, self._layers),
                       self._makeTable):
            grading.addWidget(widget)
        box.addRow(self.tr('Grading'), grading)
        self._table = QLineEdit(self._layers)
        self._table.setObjectName('gmshBuildLayerRows')
        self._table.setAccessibleName(self.tr('Layer table'))
        self._table.setPlaceholderText(self.tr(
            'count@cumulative height, e.g. 2@0.4, 3@1 (blank: the layer '
            'count above)'))
        self._table.textChanged.connect(self._tableChanged)
        box.addRow(self.tr('Layer table'), self._table)
        self._tableSummary = QLabel('', self._layers)
        self._tableSummary.setObjectName('gmshBuildLayerSummary')
        self._tableSummary.setWordWrap(True)
        box.addRow('', self._tableSummary)
        layout.addWidget(self._layers)

        buttons = QHBoxLayout()
        self._previewSweep = QPushButton(self.tr('Preview layers'), self)
        self._previewSweep.setObjectName('gmshBuildPreview')
        self._previewSweep.setToolTip(self.tr(
            'Draw the direction and where each layer falls before building'))
        self._previewSweep.clicked.connect(self.previewSweep)
        self._show = QPushButton(self.tr('Show model'), self)
        self._show.setObjectName('gmshBuildShow')
        self._show.setToolTip(self.tr(
            'Draw the model so entities can be picked'))
        self._show.clicked.connect(self.showModel)
        self._build = QPushButton(self.tr('Build'), self)
        self._build.setObjectName('gmshBuildRun')
        self._build.clicked.connect(self.build)
        self._loop = QPushButton(self.tr('Use last loop'), self)
        self._loop.setObjectName('gmshBuildUseLoop')
        self._loop.setToolTip(self.tr(
            'Fill the loop field with the loop made last'))
        self._loop.clicked.connect(self.useLastLoop)
        self._undo = QPushButton(self.tr('Remove last command'), self)
        self._undo.setObjectName('gmshBuildRemoveLast')
        self._undo.setToolTip(self.tr(
            'Take back the last built step; the model is rebuilt from the '
            'steps before it'))
        self._undo.clicked.connect(self.removeLast)
        for widget in (self._show, self._previewSweep, self._loop, self._undo,
                       self._build):
            buttons.addWidget(widget)
        layout.addLayout(buttons)

        self._steps = QListWidget(self)
        self._steps.setObjectName('gmshBuildSteps')
        self._steps.setAccessibleName(self.tr('Geometry built so far'))
        self._steps.setMaximumHeight(110)
        layout.addWidget(self._steps)
        # Plan 48 WG (DP-4215): the front / back / sides a preset declared.
        layout.addWidget(QLabel(self.tr('Patch roles'), self))
        self._roles = QTableWidget(0, 3, self)
        self._roles.setObjectName('gmshBuildRoles')
        self._roles.setAccessibleName(self.tr('Patch roles'))
        self._roles.setToolTip(self.tr(
            'The faces a 2D-case or wedge preset made, and the category each '
            'is published with. Rename a patch in the physical groups table; '
            'its role follows.'))
        self._roles.setHorizontalHeaderLabels(
            [self.tr('Patch'), self.tr('Role'), self.tr('Publishes as')])
        self._roles.setMaximumHeight(110)
        layout.addWidget(self._roles)
        self._status = AnswerLabel(self)
        self._status.setObjectName('gmshBuildStatus')
        layout.addWidget(self._status)
        self._fillOperations()
        self._asBuilt = AsBuilt(self, but=(self._kernel,))
        # Plan 48 PA3: the local API drives this panel as a person does.
        self._api = BuildApi(self)
        session = pa3_routes.announce_from_app('build', self._api)
        if session is not None:
            self.destroyed.connect(
                lambda *_a, s=session, a=self._api: pa3_routes.unregister_panel(
                    s, 'build', a))
        # Plan 50 IP4: the tool dock connects this panel now, not by a poll.
        from foammesh.view.gmsh_tools import panel_events
        panel_events.announce(self)

    # -- the form ----------------------------------------------------------- #

    def _fillOperations(self) -> None:
        group = self._group.currentData()
        kernel = self.kernel()
        self._operation.blockSignals(True)
        self._operation.clear()
        first = -1
        for op in gb.operations_in(group):
            self._operation.addItem(self.tr(op.title), op.id)
            index = self._operation.count() - 1
            reason = gb.unavailable(op.id, kernel)
            if reason:
                # DP-5603: no QStandardItem wrapper (DP-1447, combo_items)
                set_item_enabled(self._operation, index, False)
                self._operation.setItemData(
                    index, self.tr(reason), Qt.ItemDataRole.ToolTipRole)
            elif first < 0:
                first = index
        if first >= 0:
            self._operation.setCurrentIndex(first)
        self._operation.blockSignals(False)
        self._fillForm()

    def kernel(self) -> str:
        return self._kernel.currentData() or gb.DEFAULT_KERNEL

    def unavailableReason(self, op_id: str) -> str:
        """Why *op_id* is greyed on the chosen kernel ('' when it is not)."""
        return gb.unavailable(op_id, self.kernel())

    def _currentController(self):
        """DP-5721. The open case's session controller, asked each time.

        The page outlives a case (it follows a new case's controller,
        WALK-2), and this panel kept the first one it was handed: after
        another case was opened, Build went into the first case's session
        and the run of the open case never saw it."""
        controller = self._provider()
        if controller is not self._controller:
            known = self._controller is not None
            self._controller = controller
            if known:
                self._followCase(controller)
        return controller

    def _followCase(self, controller) -> None:
        """Show the open case's build, not the one before it."""
        self._lastLoop = self._pickedOn = None
        self._target = None
        self._steps.clear()
        try:
            builder = controller.builder()
        except Exception:                               # noqa: BLE001
            builder = None
        if builder is not None:
            for step in builder.steps:
                self._steps.addItem(self._stepLine(step))
            index = self._kernel.findData(builder.kernel)
            if index >= 0:
                self._kernel.blockSignals(True)
                self._kernel.setCurrentIndex(index)
                self._kernel.blockSignals(False)
                self._fillOperations()
        self.showRoles()

    def showEvent(self, event):
        super().showEvent(event)
        self.syncSteps()

    def syncSteps(self) -> bool:
        """DP-5733. Show the builder's steps when they changed elsewhere.

        Remove last command in the script panel (Export page) takes a step
        off the same builder; this list kept the step until the next case
        was opened. Returns whether the list was rebuilt."""
        if self.busy():
            return False
        try:
            builder = self._currentController().builder()
        except Exception:                               # noqa: BLE001
            return False
        lines = [self._stepLine(step) for step in builder.steps]
        shown = self.steps()
        if lines == shown:
            return False
        self._steps.clear()
        for line in lines:
            self._steps.addItem(line)
        self._followModel()
        # DP-8812. The line was still that of the step built here before.
        self._say(lines[-1] + '.' if len(lines) > len(shown) else '')
        self.showRoles()
        return True

    def _shapes(self) -> tuple:
        """DP-8480. The steps that gave the entities the numbers they have."""
        try:
            return tuple(
                (step.op_id, repr(step.values))
                for step in self._controller.builder().steps
                if gb.operation(step.op_id).kind in _RENUMBERS)
        except Exception:                               # noqa: BLE001
            return ()

    def _followModel(self, made=()) -> None:            # noqa: N802
        before, self._pickedOn = self._pickedOn, self._shapes()
        if before is None or before == self._pickedOn:
            return
        made = {tuple(entity) for entity in made}
        for field in self._fields.values():
            if isinstance(field, _EntityField):
                field.followModel(before, self._pickedOn, made)

    def _builder(self):
        controller = self._currentController()
        builder = controller.builder()
        case_path = getattr(controller, 'case_path', None)
        if case_path is not None:
            checkpoints.bind(builder, case_path)
        return builder

    def _onKernelPicked(self) -> None:
        kernel = self.kernel()
        try:
            builder = self._builder()
        except Exception as error:                      # noqa: BLE001
            self._say(str(error))
            return
        if builder.kernel == kernel:
            self._fillOperations()
            return
        if not self.setKernel(kernel, confirmed=None):
            self._kernel.blockSignals(True)
            self._kernel.setCurrentIndex(self._kernel.findData(
                builder.kernel))
            self._kernel.blockSignals(False)

    def setKernel(self, kernel: str, confirmed=True) -> bool:
        """Choose the project's kernel.  With geometry built it asks first
        (*confirmed* ``None``) or goes ahead (``True``); ``False`` refuses."""
        try:
            builder = self._builder()
            if builder.kernel == kernel:
                return True
            # DP-7902: said before the question, which it would undo
            builder.refuse_if_meshed('geometry kernel', built_only=True)
            built = [s for s in builder.steps if s.op_id != 'parameter']
            if built:
                if confirmed is None:
                    # Plan 50 IP19. Asked without a nested event loop: the
                    # answer calls this again. Until it comes the kernel is
                    # unchanged, so the caller shows the current one.
                    from widgets import async_message_box
                    result = []
                    async_message_box.askQuestion(
                        self, self.tr('Change the geometry kernel'),
                        self.tr(checkpoints.describe_kernel_change(
                            builder, kernel)) + '\n\n'
                        + self.tr('Change it?'),
                        then=lambda answer: result.append(self.setKernel(
                            kernel, confirmed=answer == QMessageBox.Yes)))
                    return result[0] if result else False
                if not confirmed:
                    self._say(self.tr('The geometry kernel was not changed.'))
                    return False
            changed = builder.set_kernel(kernel, confirm=True)
        except Exception as error:                      # noqa: BLE001
            self._say(str(error))
            return False
        self._kernel.blockSignals(True)
        self._kernel.setCurrentIndex(self._kernel.findData(kernel))
        self._kernel.blockSignals(False)
        # Plan 48 GB: the steps the new kernel has were built again; the
        # list shows them, and the status line names the ones it refused.
        self._steps.clear()
        for step in builder.steps:
            self._steps.addItem(self._stepLine(step))
        self._fillOperations()
        self.showRoles()
        self._say(self.reimportText(changed or {}, kernel))
        self.kernelChanged.emit(kernel)
        return True

    def reimportText(self, changed: dict, kernel: str) -> str:
        """The status line after a kernel change: what was built again and
        what was refused, by name."""
        text = self.tr('Geometry kernel: %s.') % gb.KERNEL_TITLES[kernel]
        if not changed.get('cleared'):
            return text
        again = len(changed.get('reimported') or ())
        text += ' ' + (self.tr('1 step built again.') if again == 1 else
                       self.tr('%d steps built again.') % again)
        refused = changed.get('refused') or ()
        if refused:
            text += ' ' + self.tr('Refused: %s.') % '; '.join(
                '%s (step %d): %s' % (r['title'], r['step'], r['reason'])
                for r in refused)
        return text

    def _created(self, step) -> str:
        made = ' '.join(entities.chip_text(tuple(c)) for c in step.created)
        # DP-8454. What a loop took, in the order and direction it took it.
        dim = 1 if getattr(step, 'op_id', '') in (
            'curve_loop', 'surface_from_curves') else 2
        taken = ' '.join(entities.chip_text((dim, int(tag)))
                         for tag in getattr(step, 'taken', None) or ())
        taken = taken and ' (%s)' % taken
        if made:
            return made + taken
        # A loop or a parametric geometry is not a model entity; its number
        # is what a later step asks for (DP-5558).
        if getattr(step, 'geometry', None) is not None:
            return self.tr('geometry %d') % step.geometry
        if getattr(step, 'loop', None) is not None:
            return self.tr('loop %d') % step.loop + taken
        if getattr(step, 'op_id', '') == 'parameter':
            # DP-7177 / DP-7208: a parameter makes no entity; the status
            # line and the list of commands both name it as set.
            return self.tr('%s set') % (
                getattr(step, 'parameter', '')
                or (getattr(step, 'values', None) or {}).get('name', ''))
        return self.tr('nothing new')

    def _stepLine(self, step) -> str:
        return '%s: %s' % (step.title, self._created(step))

    def removeLast(self) -> None:
        if self.busy():
            return
        try:
            builder = self._builder()
        except Exception as error:                      # noqa: BLE001
            self._say(str(error))
            return
        self._pickedOn = self._shapes()
        self._say(self.tr('Removing the last command…'))

        def work():
            try:
                self._bridge.removed.emit(checkpoints.remove_last(builder))
            except Exception as error:                  # noqa: BLE001
                self._bridge.failed.emit(str(error))

        self._worker = threading.Thread(target=work, name='gmsh-build-undo',
                                        daemon=True)
        self._worker.start()

    def _onRemoved(self, result) -> None:
        self._worker = None
        for _ in range(result.get('steps_removed', 0)):      # DP-8292
            if self._steps.count():
                self._steps.takeItem(self._steps.count() - 1)
        self._followModel()
        self._say(self.tr(result.get('text') or 'Removed.'))
        self.showRoles()
        self.removedLast.emit(result)
        if self._entityPanel is None:
            return
        left = result.get('entities')
        if left and not any(left.values()):
            self._entityPanel.modelGone()                    # DP-8105
        else:
            self.showModel()

    def operationId(self) -> str:
        return self._operation.currentData()

    def selectOperation(self, op_id: str) -> None:
        op = gb.operation(op_id)
        self._group.setCurrentIndex(self._group.findData(op.group))
        self._operation.setCurrentIndex(self._operation.findData(op_id))

    def _fillForm(self) -> None:
        while self._form.rowCount():
            self._form.removeRow(0)
        self._fields = {}
        op_id = self._operation.currentData()
        self._layers.setVisible(op_id in gb.LAYER_TABLE_OPS)
        self._previewSweep.setVisible(
            bool(op_id) and gb.operation(op_id).kind
            in gb.GeometryBuilder.SWEEPS)
        if not op_id:
            return
        for spec in gb.operation(op_id).fields:
            if spec.kind == gb.ENTITIES:
                widget = _EntityField(spec, self, gb.takes_direction(
                    self.operationId(), spec.name))
                widget.pickRequested.connect(self._requestPick)
            elif spec.kind == gb.BOOLEAN:
                widget = QCheckBox(self)
                widget.setChecked(bool(spec.default))
            elif spec.kind == gb.CHOICE:
                widget = QComboBox(self)
                for choice in spec.choices:             # DP-8964
                    widget.addItem(self.tr(gb.choice_words(spec, choice)),
                                   choice)
                widget.setCurrentIndex(widget.findData(spec.default))
                if spec.help:
                    widget.setToolTip(self.tr(spec.help))
            elif spec.kind == gb.TEXT and spec.length:
                # DP-6549: a list of lengths (fillet radii, chamfer
                # distances), each typed in the display unit
                widget = LengthListEdit(self)
                _set_length_list(widget, spec.default)
                if spec.help:
                    widget.setToolTip(spec.help)
            else:
                # UXB3c: a length is typed in the project display unit;
                # values() hands the operation model units.
                widget = (LengthExpressionEdit(self) if spec.length
                          else QLineEdit(self))
                default = spec.default
                text = '' if default in (None, '') else (
                    ('%g' % default) if isinstance(default, float)
                    else str(default))
                if spec.length:
                    widget.setModelText(text)
                    if spec.name in _DISTANCES:
                        widget.textChanged.connect(self._distanceChanged)
                else:
                    widget.setText(text)
                if spec.help:
                    widget.setToolTip(spec.help)
            widget.setObjectName('gmshBuildField_' + spec.name)
            widget.setAccessibleName(spec.title)
            self._fields[spec.name] = widget
            if spec.length:
                self._form.addRow(self.tr(spec.title),
                                  length_expression_cell(widget, self))
            else:
                self._form.addRow(self.tr(spec.title), widget)
        self._distanceChanged()

    def values(self) -> dict:
        out = {}
        for name, widget in self._fields.items():
            if isinstance(widget, _EntityField):
                out[name] = widget.value
            elif isinstance(widget, QCheckBox):
                out[name] = widget.isChecked()
            elif isinstance(widget, QComboBox):
                out[name] = widget.currentData()
            elif isinstance(widget, LengthExpressionEdit):
                out[name] = widget.modelText()
            elif isinstance(widget, LengthListEdit):
                out[name] = _length_list_model_text(widget)
            else:
                out[name] = widget.text()
        if self.operationId() in gb.LAYER_TABLE_OPS \
                and self._table.text().strip():
            out['layer_table'] = self._table.text().strip()
        return out

    def setValue(self, name: str, value) -> None:
        widget = self._fields[name]
        if isinstance(widget, _EntityField):
            widget.set(value)
        elif isinstance(widget, QCheckBox):
            widget.setChecked(bool(value))
        elif isinstance(widget, QComboBox):
            index = widget.findData('' if value is None else str(value))
            if index >= 0:
                widget.setCurrentIndex(index)
        elif isinstance(widget, LengthExpressionEdit):
            widget.setModelText(str(value))
        elif isinstance(widget, LengthListEdit):
            _set_length_list(widget, value)
        else:
            widget.setText(str(value))

    # -- picking ------------------------------------------------------------ #

    def _requestPick(self, field) -> None:
        if self._entityPanel is None:
            self._say(self.tr('There is no viewport to pick in.'))
            return
        self._target = field
        self._pickBodies()
        kind = field.filterName()
        if (kind is None and gb.operation(self.operationId()).kind == 'boolean'
                and not (self.operationId() == 'fragment'
                         and field.spec.name == 'tools')):
            # DP-9269: surfaces stay pickable as the tools that cut a solid
            kind = SOLIDS
        if not self._entityPanel.pickFor(kind):
            self._target = None
            self._say(self._entityPanel.status())
            return
        self._say(self.tr('Pick %s in the viewport; Enter accepts.')
                  % field.spec.title.lower())

    def _onPickRefused(self, reason: str) -> None:
        if self._target is not None:
            self._target = None
            self._say(reason)

    def _onPicked(self, chosen) -> None:
        field, self._target = self._target, None
        if field is None:
            return
        field.set(chosen)
        self._say(self.tr('%d picked for %s.')
                  % (len(chosen), field.spec.title.lower()))

    # -- parameters --------------------------------------------------------- #

    def setParameter(self) -> None:
        name, expression = self._pname.text().strip(), self._pvalue.text()
        try:
            controller = self._currentController()
            parameters = controller.parameters()
            parameters.set(name, expression)
        except Exception as error:                      # noqa: BLE001
            self._say(str(error))
            return
        self._showParameters(parameters)
        self._say(self.tr('Parameter %s set.') % name)
        # the value also reaches Gmsh's parser, so an exported script has it
        sent = {'name': name, 'value': expression}
        if self._plabel.text().strip():
            sent['label'] = self._plabel.text().strip()
        if self._ppath.text().strip():
            sent['path'] = self._ppath.text().strip()
        self._run(('parameter', sent))

    def _showParameters(self, parameters) -> None:
        rows = parameters.rows()
        self._ptable.setRowCount(len(rows))
        for row, (name, text, value) in enumerate(rows):
            for column, cell in enumerate((name, text, '%g' % value)):
                self._ptable.setItem(row, column, QTableWidgetItem(cell))
        self._distanceChanged()

    # -- running ------------------------------------------------------------ #

    def busy(self) -> bool:
        # Also while the end of a step, or of a Cancel, is still to be shown.
        return (self._preparing or self._running is not None
                or self._ending is not None
                or self._worker is not None)       # not delivered (DP-8588)

    def status(self) -> str:
        return self._status.text()

    def steps(self) -> list:
        return [self._steps.item(i).text() for i in range(self._steps.count())]

    def _say(self, text: str) -> None:
        text = display_unit.in_text(text)
        self._status.setText(text)

    def forgetCase(self) -> None:
        """DP-7933. The picks are entities of the case that closed."""
        self._target = self._lastLoop = self._pickedOn = None
        self._steps.clear()                                  # DP-8794
        for field in self.findChildren(_EntityField):
            field.set(())
            field._typed.clear()                             # noqa: SLF001
            field._held.clear()                              # noqa: SLF001
        for field in (self._pname, self._pvalue, self._plabel, self._ppath,
                      self._table):                          # DP-8150
            field.clear()
        # DP-8168. The box follows the kernel of a project; none is open.
        self._kernel.blockSignals(True)
        self._kernel.setCurrentIndex(self._kernel.findData(gb.DEFAULT_KERNEL))
        self._kernel.blockSignals(False)
        self._asBuilt.putBack()
        self._fillOperations()
        self._fillForm()
        self._say('')

    def showModel(self) -> None:
        if self._entityPanel is not None:
            self._pickBodies()
            self._entityPanel.showModel()

    def _pickBodies(self) -> None:
        """DP-8364. A step is made on the bodies, not on the outer domain."""
        ask = getattr(self._entityPanel, 'pickBodies', None)
        if ask is not None:
            ask(True)

    def useLastLoop(self) -> None:
        if self._lastLoop is None:
            self._say(self.tr('No loop has been made yet.'))
            return
        for name in ('loops', 'shells'):
            if name in self._fields:
                self.setValue(name, str(self._lastLoop))
                return
        self._say(self.tr('This operation has no loop field.'))

    def build(self) -> None:
        if self.busy():
            return
        for name, field in self._fields.items():
            # DP-8454: a text that was not taken is not left out in silence.
            reason = isinstance(field, _EntityField) and field._fromTyped()
            if reason:
                self._say('%s: %s' % (self.tr(field.spec.title), reason))
                return
        self._run((self.operationId(), self.values()))

    # -- the layer table and the sweep preview (Plan 48 GM6) ----------------- #

    def makeLayerTable(self) -> None:
        """Fill the layer table from the grading preset."""
        try:
            total, first = self._totalLength(), None
            if self._gradeFirst.text().strip():
                first = self._typedLength(self._gradeFirst)
            rows = layer_preview.grade(
                self._grading.currentData(),
                int(float(self._gradeLayers.text() or 0)),
                float(self._gradeRatio.text() or 1.0),
                first, total or 1.0)
        except (layer_preview.LayerTableRefusal, ValueError) as error:
            self._say(str(error))
            return
        self._table.setText(layer_preview.table_text(rows))

    def _totalLength(self) -> float | None:
        """The length the first-height preset measures against, in model
        units: the typed distance or the length of the vector. ``None`` when
        no distance is typed; heights are then parts of the whole.

        DP-7327. Read as the builder reads it, in any project unit; a text it
        cannot read is refused, not skipped.
        """
        values = {}
        for name in _DISTANCES:
            widget = self._fields.get(name)
            if widget is not None and widget.text().strip():
                values[name] = abs(self._typedLength(widget))
        for name in ('distance', 'thickness'):
            if values.get(name):
                return values[name]
        vector = [values.get(n, 0.0) for n in ('dx', 'dy', 'dz')]
        return sum(v * v for v in vector) ** 0.5 or None

    def _typedLength(self, widget) -> float:
        """The length typed in *widget*, in model units, as the builder reads
        it; ``BuildRefusal`` in the words typed when it cannot."""
        text = widget.modelText()
        try:
            return gb.evaluate(text)
        except gb.BuildRefusal:
            pass                        # it may name a parameter
        try:
            names = self._currentController().parameters().values()
        except Exception:                               # noqa: BLE001
            names = {}
        try:
            return gb.evaluate(text, names)
        except gb.BuildRefusal as error:
            raise gb.BuildRefusal('%s: %s' % (
                widget.accessibleName(), str(error).replace(
                    repr(text), repr(widget.text())))) from None

    def _distanceChanged(self, *_args) -> None:
        """DP-7328. The first height's unit and the summary follow a distance
        (whose text also changes with the project unit)."""
        if self.operationId() not in gb.LAYER_TABLE_OPS:
            return
        try:
            part = self._totalLength() is None
        except gb.BuildRefusal:
            part = False                # a distance is typed, badly
        self._gradeFirst.setPart(part)
        self._tableChanged(self._table.text())

    def layerRows(self) -> list:
        return layer_preview.parse_table(self._table.text())

    def _tableChanged(self, text) -> None:
        if not str(text).strip():
            self._tableSummary.setText('')
            return
        try:
            rows, total = layer_preview.parse_table(text), self._totalLength()
            info = layer_preview.summary(rows, total or 1.0)
        except (layer_preview.LayerTableRefusal, gb.BuildRefusal) as error:
            self._tableSummary.setText(display_unit.in_text(error))
            return
        said = self.tr('%1 layers; first %2, last %3 (growth %4).')
        if total:
            first, last = (display_unit.format_length(info[end])
                           for end in ('first', 'last'))
        else:
            first, last = ('%.4g' % info[end] for end in ('first', 'last'))
            said += ' ' + self.tr(
                'No distance is typed, so these are parts of the whole.')
        self._tableSummary.setText(
            said.replace('%1', str(info['layers']))
            .replace('%2', first).replace('%3', last)
            .replace('%4', '%.3g' % info['growth']))

    def previewSweep(self) -> None:
        if self.busy():
            return
        op_id, values = self.operationId(), self.values()
        try:
            builder = self._builder()
        except Exception as error:                      # noqa: BLE001
            self._say(str(error))
            return
        self._say(self.tr('Working out the layers…'))

        def work():
            try:
                self._bridge.previewed.emit(builder.preview(op_id, values))
            except Exception as error:                  # noqa: BLE001
                self._bridge.failed.emit(str(error))

        self._worker = threading.Thread(target=work, name='gmsh-build-preview',
                                        daemon=True)
        self._worker.start()

    def _onPreviewed(self, result) -> None:
        self._worker = None
        self.showSweepPreview(result)

    def showSweepPreview(self, result) -> str:
        """Draw the layers of a sweep and say how many there are."""
        self._say(self.tr('%1 layers will fall at the marks drawn.').replace(
            '%1', str(result.get('layer_count', 0))))
        self.sweepPreview.emit(result.get('segments', []))
        return self._status.text()

    def _run(self, job) -> None:
        op_id, values = job
        try:
            controller = self._currentController()
        except Exception as error:                      # noqa: BLE001
            self._say(str(error))
            return
        picked = any(isinstance(field, _EntityField) and field.value
                     for field in self._fields.values())

        def prepared(reason='', cancelled=False):
            self._preparing = False
            if controller is not self._controller:
                return                               # another case is open
            if reason and (cancelled or picked):
                self._say(reason)
            else:                       # a solid of its own needs no import
                self._runNow(controller, op_id, values)

        self._preparing = True
        if not when_prepared(controller, self._client, say=self._say,
                             then=prepared, refused=prepared):
            self._preparing = False
            self._runNow(controller, op_id, values)

    def _runNow(self, controller, op_id, values) -> None:
        self._pickedOn = self._shapes()
        self._say(self.tr('Building…'))
        self._running = running = (controller, gb.operation(op_id).title)
        QTimer.singleShot(self.LONG_MS, self,
                          partial(weak_slot(self._tookLong), running))

        def work():
            try:
                self._bridge.done.emit(controller.build(op_id, values))
            except Exception as error:                  # noqa: BLE001
                self._bridge.failed.emit(str(error))

        self._worker = threading.Thread(target=work, name='gmsh-build',
                                        daemon=True)
        self._worker.start()

    # -- DP-8510: a step that takes long ------------------------------------ #

    #: A step that has not ended by then is a run like the others, with its
    #: Cancel; most end at once and are not worth an entry in the run list.
    LONG_MS = 500
    #: The step under way ``(controller, title)``, its run, and what is said
    #: or done once the model is back.
    _running = _handle = _ending = None

    def _tookLong(self, running) -> None:
        if self._running is not running:
            return                               # that step has ended
        from foammesh.view.gmsh_workflow.generate_panel import (
            beginSessionAction)

        controller, title = running
        if self._handle is None:
            self._handle = beginSessionAction(controller,
                                              self.tr('Build %s') % title)
        if getattr(controller, 'reading_geometry', False):
            self._say(self.tr(
                'Building… Gmsh reads the imported geometry first. This can '
                'take minutes with millions of triangles; Cancel in the '
                'status bar stops it.'))
        else:                                    # it may start on it later
            QTimer.singleShot(self.LONG_MS, self,
                              partial(weak_slot(self._tookLong), running))

    def _cancelled(self, ok: bool, message: str, after) -> bool:
        """End the run of the step; when it was cancelled, put the model
        back, then call *after* with what went wrong with that."""
        running, self._running = self._running, None
        handle, self._handle = self._handle, None
        if handle is None or handle.finish(ok, message) != 'cancelled':
            return False
        from foammesh.core.facade.plan48.pa2_routes import begin_putting_back

        controller = running[0]
        self._say(self.tr('Cancelled, putting the model back…'))
        self._ending = (after, running[1])
        self._handle = begin_putting_back(controller)

        def work():
            problem = ''
            try:
                controller.recover()
            except Exception as error:                  # noqa: BLE001
                problem = str(error) or type(error).__name__
            self._bridge.recovered.emit(problem)

        self._worker = threading.Thread(target=work, name='gmsh-recover',
                                        daemon=True)
        self._worker.start()
        return True

    def _onRecovered(self, problem: str) -> None:
        (after, title), self._ending = self._ending, None
        handle, self._handle = self._handle, None
        self._worker = None
        if handle is not None:
            handle.finish(not problem, problem)
        after(title, problem)

    def _sayCancelled(self, title: str, problem: str) -> None:
        self._say(self.tr('%s: cancelled. %s') % (title, (
            problem[:1].upper() + problem[1:].rstrip('.') + '.') if problem
            else self.tr('The model is as it was.')))

    # -- patch roles (Plan 48 WG, DP-4215) ---------------------------------- #

    _ROLE_TITLES = {'front': 'front', 'back': 'back',
                    'front_and_back': 'front and back', 'sides': 'sides'}

    def roleRows(self) -> list:
        """``[{'name', 'role', 'category', 'default', ...}]`` as listed."""
        try:
            return self._builder().roles()
        except Exception:                               # noqa: BLE001
            return []

    def showRoles(self, rows=None) -> None:
        """List the declared patch roles (the builder's, unless given)."""
        rows = self.roleRows() if rows is None else list(rows)
        table = self._roles
        table.blockSignals(True)
        table.setRowCount(len(rows))
        for index, row in enumerate(rows):
            for column, text in enumerate((
                    row['name'], self.tr(self._ROLE_TITLES.get(
                        row['role'], row['role'])))):
                item = QTableWidgetItem(text)
                item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                table.setItem(index, column, item)
            box = QComboBox(table)
            box.setObjectName('gmshBuildRoleCategory')
            box.setAccessibleName(self.tr('Publishes as: %1').replace(
                '%1', row['name']))
            for category in gb.ROLE_CATEGORIES.get(row['default'],
                                                   (row['default'],)):
                box.addItem(self.tr(humanise_option(category)), category)
            box.setCurrentIndex(max(0, box.findData(row['category'])))
            box.currentIndexChanged.connect(
                lambda _i, b=box, n=row['name']: self.setRoleCategory(
                    n, b.currentData()))
            table.setCellWidget(index, 2, box)
        table.blockSignals(False)

    def setRoleCategory(self, name: str, category: str) -> bool:
        """Choose the category the patch *name* publishes with."""
        try:
            self._builder().set_role_category(name, category)
        except Exception as error:                      # noqa: BLE001
            self._say(str(error))
            self.showRoles()
            return False
        self.showRoles()
        self._say(self.tr('%1 publishes as %2.').replace('%1', name)
                  .replace('%2', self.tr(
                      humanise_option(category)).lower()))
        return True

    def refreshRoles(self) -> None:
        """List the roles now, then follow any rename made in the group
        table (the session is asked on a worker)."""
        self.showRoles()
        try:
            builder = self._builder()
            controller = self._controller
        except Exception:                               # noqa: BLE001
            return
        if not builder.roles() or not hasattr(controller, 'physical_editor'):
            return

        def work():
            try:
                groups = [(g.dim, g.tag, g.name, g.entities)
                          for g in controller.physical_editor().groups()]
                self._bridge.rolesFound.emit(builder.follow_names(groups))
            except Exception:                           # noqa: BLE001
                pass

        threading.Thread(target=work, name='gmsh-build-roles',
                         daemon=True).start()

    def _onDone(self, step) -> None:
        self._worker = None
        if self._cancelled(True, '', lambda *_told: self._showStep(step)):
            return                      # too late: it is built, and is shown
        self._showStep(step)

    def _showStep(self, step) -> None:
        created = self._created(step)
        self._steps.addItem(self._stepLine(step))
        self._followModel(getattr(step, 'created', None) or ())
        if getattr(step, 'roles', None):
            self.refreshRoles()
        loop = getattr(step, 'loop', None)
        if loop is not None:
            self._lastLoop = loop
        # DP-7208. One wording: the status line is the list's line.
        self._say(self.tr('%s: %s.') % (step.title, created))
        self.built.emit(step)
        if step.op_id != 'parameter':
            self.showModel()
            seen = getattr(self._entityPanel, '_intoView', None)
            if seen is not None:
                seen()                              # DP-8587: over a mesh

    def _onFailed(self, message: str) -> None:
        self._worker = None
        if self._cancelled(False, message, self._sayCancelled):
            return
        self._say(message)


class BuildApi:
    """What the local API does on the open Geometry build panel (Plan 48
    PA3); registered on the case session, called by ``pa3_routes``."""

    def __init__(self, panel: GmshGeometryBuildPanel):
        self._panel = panel

    @staticmethod
    def _gui(function, *args):
        from foammesh.view.gmsh_tools.window_actions import on_gui_thread
        return on_gui_thread(function, *args)

    def show_model(self) -> dict:
        """The Show model button: draw the entities so they can be picked."""
        def run():
            panel = self._panel
            if panel._entityPanel is None:                # noqa: SLF001
                raise ValueError('there is no viewport to show the model in')
            panel.showModel()
            return {'status': panel._entityPanel.status()}  # noqa: SLF001
        return self._gui(run)

    def show_sweep_preview(self, result) -> str:
        """The viewport draws the layers of a sweep; the status line."""
        return self._gui(self._panel.showSweepPreview, result)

    def roles(self) -> list:
        """The Patch roles table: one row per declared patch."""
        return self._gui(self._panel.roleRows)

    def set_role_category(self, name: str, category: str) -> list:
        """Choose what a declared patch publishes as, as the combo does;
        the rows after the change.  A refusal raises ``ValueError``."""
        def run():
            panel = self._panel
            if not panel.setRoleCategory(name, category):
                raise ValueError(panel.status())
            return panel.roleRows()
        return self._gui(run)

    def show_roles(self) -> None:
        """Redraw the table from the project (after a route changed it)."""
        self._gui(self._panel.showRoles)
