"""The Generate actions as a panel (Plan 41 GN12).

Pick an action, set the controls it takes, run it on the resident Gmsh
session, and read the stage timeline.  The controls come from
``core/gmsh/generate_actions.py`` and the option catalogue, so an action shows
exactly the Gmsh options it can take.  An option is sent only when its box is
ticked: a value left alone is the value the project or the Options list set.

The session work runs on a worker thread; the page shows "running" and the
Cancel button ends it (the session is then rebuilt from its log).
"""
from __future__ import annotations

import threading

from PySide6.QtCore import QEvent, QObject, Qt, Signal
from PySide6.QtWidgets import (
    QAbstractSpinBox, QApplication, QCheckBox, QComboBox, QFormLayout, QHBoxLayout, QHeaderView, QLabel,
    QLineEdit, QPushButton, QSpinBox, QTableWidget, QTableWidgetItem,
    QVBoxLayout, QWidget,
)
from shiboken6 import isValid

from foammesh.core import display_unit
from foammesh.view.theming.metrics import CompactSpinBox
from foammesh.view.workflow_controls.length_box import (
    ModelLengthBox, UnitLabel, format_model_units,
)
from foammesh.view.main_window.flow_layout import FlowLayout
from foammesh.view.theming.sheet_form import elide_combos
from foammesh.view.widgets.answer_label import AnswerLabel
from foammesh.view.widgets.enable_in_place import enable_in_place
from foammesh.core.gmsh import generate_actions as actions
from foammesh.core.gmsh import option_catalogue as catalogue
from foammesh.core.gmsh.session_entities import typed_as_stored
from widgets.typed_number import NumberEdit

from .shared_pick import SharedPick
from foammesh.core.selection.mesh_on_screen import mesh_on_screen

#: name -> (label, kind, default, extra); Plan 48 PA2: the tables are in
#: ``core/gmsh/generate_actions.py`` so the local API publishes the same ones.
ARGUMENTS = actions.ARGUMENTS

#: Where an action's argument means something other than the table above.
ARGUMENT_OVERRIDES = actions.ARGUMENT_OVERRIDES

#: The quality the Poor button looks below until the user types another.
#: A name, not a literal: it is the value in the box, not a label on it.
DEFAULT_BELOW = '0.1'

#: The pick filter each entity argument starts with.
PICK_FILTERS = actions.PICK_FILTERS
ELEMENT_PICK_FILTERS = actions.ELEMENT_PICK_FILTERS


def beginSessionAction(controller, name: str):
    """Start the run entry of a Gmsh session action (Plan 42 SG16)."""
    from foammesh.core.facade.plan48.pa2_routes import begin_session_action

    return begin_session_action(controller, name)


def _sentence(text: str) -> str:
    text = str(text).strip()
    return text if text.endswith(('.', '!', '?', '…')) else text + '.'


class _Bridge(QObject):
    finished = Signal(object)
    failed = Signal(str)
    #: The model is put back after a run that stopped: '' or what is wrong.
    recovered = Signal(str)
    #: GM7: (the line to fill, the text) / (the message).
    filled = Signal(object, str)
    pickFailed = Signal(str)


class _PickLine(QWidget):
    """A list of entities or elements: typed, or picked in the viewport.

    ``Pick`` starts the application's Pick tool with the filter chosen beside
    it. For elements the picked entities are turned into their element tags;
    ``Poor`` fills the tags of the elements below a quality.
    """

    pickRequested = Signal(object)
    poorRequested = Signal(object, float)

    def __init__(self, name: str, elements: bool, parent=None):
        super().__init__(parent)
        self.name = name
        self.elements = elements
        # DP-8006. The buttons wrap under the line: beside it they were
        # wider than the settings column and were cut at its right edge.
        lines = QVBoxLayout(self)
        lines.setContentsMargins(0, 0, 0, 0)
        self.edit = QLineEdit(self)
        self.edit.setObjectName('gmshGenerate_' + name)
        if not elements:
            self.edit.setPlaceholderText(self.tr('S5, V1 or 2:5, 3:1'))
        lines.addWidget(self.edit)
        box = FlowLayout()
        lines.addLayout(box)
        self.filter = QComboBox(self)
        self.filter.setObjectName('gmshGeneratePickFilter_' + name)
        self.filter.setAccessibleName(self.tr('Pick filter'))
        for word in (ELEMENT_PICK_FILTERS if elements else PICK_FILTERS):
            self.filter.addItem(self.tr(word), word)
        self.filter.setCurrentIndex(self.filter.findData('Surfaces'))
        box.addWidget(self.filter)
        self.pick = QPushButton(self.tr('Pick'), self)
        self.pick.setObjectName('gmshGeneratePick_' + name)
        self.pick.setAccessibleName(self.tr('Pick in the viewport'))
        self.pick.clicked.connect(lambda _c=False: self.pickRequested.emit(
            self))
        box.addWidget(self.pick)
        self.below = None
        self.poor = None
        if elements:
            self.below = NumberEdit(self)
            self.below.setObjectName('gmshGenerateBelow')
            self.below.setText(DEFAULT_BELOW)
            self.below.setMaximumWidth(48)
            self.below.setAccessibleName(self.tr('Quality below'))
            box.addWidget(self.below)
            self.poor = QPushButton(self.tr('Poor'), self)
            self.poor.setObjectName('gmshGeneratePoor')
            self.poor.setToolTip(self.tr(
                'Fill the tags of the elements whose quality (minSICN) is '
                'below the number beside this button'))
            self.poor.clicked.connect(self._emitPoor)
            box.addWidget(self.poor)

    def poorLimit(self) -> float:
        """The quality the Poor button looks below (0.1 when unreadable)."""
        try:
            return float(self.below.text())
        except ValueError:
            return 0.1

    def _emitPoor(self, _checked=False) -> None:
        self.poorRequested.emit(self, self.poorLimit())

    def text(self) -> str:
        return self.edit.text()

    def setText(self, text: str) -> None:
        self.edit.setText(text)

    def setAccessibleName(self, name: str) -> None:
        self.edit.setAccessibleName(name)


class GmshGeneratePanel(QWidget):
    """Run Gmsh's Mesh-module actions on the project's resident session."""

    stageFinished = Signal(object)
    #: Plan 48 PA2. Every run ends here, whatever its outcome: a dict with
    #: ``outcome`` (done, failed, cancelled), ``stage`` (or ``None``),
    #: ``message`` (the status line) and ``job_id``.
    runEnded = Signal(object)

    def __init__(self, controller_provider, parent=None):
        super().__init__(parent)
        self._provider = controller_provider
        self._job_id = ''
        self._running = None                 # DP-7189
        self._api = GenerateApi(self)
        self._controller = None
        self._worker = None
        self._handle = None
        self._bridge = _Bridge(self)
        self._bridge.finished.connect(self._onFinished)
        self._bridge.failed.connect(self._onFailed)
        self._bridge.recovered.connect(self._onRecovered)
        self._bridge.filled.connect(self._onFilled)
        self._bridge.pickFailed.connect(self._onPickFailed)
        self._picker = None
        self._pick_line = None
        self._argument_widgets: dict = {}
        self._option_widgets: dict = {}
        self.setObjectName('gmshGeneratePanel')
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)

        self._action = QComboBox(self)
        self._action.setObjectName('gmshGenerateAction')
        self._action.setToolTip(self.tr(
            'The one step to run on the mesh of this session'))
        self._action.setAccessibleName(self.tr('Generate action'))
        for item in actions.ACTIONS.values():
            self._action.addItem(item.title, item.id)
        self._action.currentIndexChanged.connect(self._rebuildForm)
        layout.addWidget(self._action)

        self._help = QLabel(self)
        self._help.setObjectName('gmshGenerateHelp')
        self._help.setWordWrap(True)
        layout.addWidget(self._help)

        self._form_host = QWidget(self)
        self._form = QFormLayout(self._form_host)
        self._form.setContentsMargins(0, 0, 0, 0)
        # DP-8006. A label and its field go on two lines where one is too
        # narrow for both; the page was cut at its right edge instead.
        self._form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        layout.addWidget(self._form_host)

        row = QHBoxLayout()
        self._run = QPushButton(self.tr('Run'), self)
        self._run.setObjectName('gmshGenerateRun')
        self._run.clicked.connect(self.runSelected)
        row.addWidget(self._run)
        self._cancel = QPushButton(self.tr('Cancel'), self)
        self._cancel.setObjectName('gmshGenerateCancel')
        self._cancel.setEnabled(False)
        self._cancel.clicked.connect(self.cancelRunning)
        row.addWidget(self._cancel)
        row.addStretch(1)
        layout.addLayout(row)

        self._status = AnswerLabel(self)
        self._status.setObjectName('gmshGenerateStatus')
        layout.addWidget(self._status)

        self._table = QTableWidget(0, 5, self)
        self._table.setObjectName('gmshGenerateTimeline')
        self._table.setAccessibleName(self.tr('Stage timeline'))
        self._table.setHorizontalHeaderLabels([
            self.tr('Stage'), self.tr('Time (s)'), self.tr('Nodes'),
            self.tr('Elements'), self.tr('Result')])
        # DP-7222. The columns count what the Mesh statistics line counts.
        for column in (2, 3):
            self._table.horizontalHeaderItem(column).setToolTip(self.tr(
                'The mesh the viewport draws, as the Mesh statistics line '
                'counts it: the volume and surface elements of a volume mesh '
                '(each once) and the nodes they use. Hover a cell for the '
                'elements of every dimension, points and lines included.'))
        self._table.horizontalHeader().setSectionResizeMode(
            QHeaderView.Stretch)
        self._table.setEditTriggers(QTableWidget.NoEditTriggers)
        self._table.setTabKeyNavigation(False)
        self._table.setMinimumHeight(120)
        layout.addWidget(self._table)
        self._rebuildForm()
        self.registerApi()
        # Plan 50 IP4: the tool dock connects this panel now, not by a poll.
        from foammesh.view.gmsh_tools import panel_events
        panel_events.announce(self)

    # -- the form ------------------------------------------------------------ #

    def currentActionId(self) -> str:
        return self._action.currentData()

    def _clearForm(self) -> None:
        while self._form.rowCount():
            self._form.removeRow(0)
        self._argument_widgets.clear()
        self._option_widgets.clear()

    def _rebuildForm(self, *_args) -> None:
        chosen = actions.action(self.currentActionId())
        self._help.setText(chosen.help)
        self._clearForm()
        for name in chosen.arguments:
            label, kind, default, extra = ARGUMENT_OVERRIDES.get(
                (chosen.id, name)) or ARGUMENTS[name]
            self._argument_widgets[name] = widget = self._argumentEditor(
                kind, default, extra, label, name)
            self._form.addRow(self._caption(self.tr(label), widget), widget)
        for name in chosen.options:
            option = catalogue.get(name)
            if option is None:
                continue        # an option this Gmsh build lacks is not offered
            self._addOptionRow(option)
        elide_combos(self._form_host)
        self._applyAlgorithm()

    # -- the High-order tools: what each algorithm leaves active (GM7) ------- #

    def _applyAlgorithm(self) -> None:
        """Gmsh's window greys the fields an algorithm does not use."""
        chooser = self._argument_widgets.get('algorithm')
        if chooser is None:
            return
        try:
            chooser.currentIndexChanged.disconnect(self._applyAlgorithm)
        except (RuntimeError, TypeError):
            pass
        chooser.currentIndexChanged.connect(self._applyAlgorithm)
        row = next((r for r in actions.REGULARIZE_ALGORITHMS
                    if r[0] == chooser.currentData()), None)
        active = set(row[3]) if row else set()
        for name, (use, editor, _option) in self._option_widgets.items():
            on = name in active
            use.setEnabled(on)
            editor.setEnabled(on)
            if not on:
                use.setChecked(False)
        enable_in_place(self._run, bool(row and row[2]) and not self.busy())

    def _argumentEditor(self, kind, default, extra, label, name=''):
        if kind == 'fixed':
            widget = QLineEdit(self)
            widget.setText(str(default))
            widget.setEnabled(False)
            widget.setToolTip(self.tr(
                'Gmsh 4.15.2 has no option for this field of its window, '
                'and its API runs with %s. It cannot be changed here.')
                % default)
        elif kind == 'text' and name in ('entities', 'elements'):
            widget = _PickLine(name, name == 'elements', self)
            widget.pickRequested.connect(self._startPick)
            widget.poorRequested.connect(self._findPoor)
        elif kind == 'bool':
            widget = QCheckBox(self)
            widget.setChecked(bool(default))
        elif kind == 'int':
            widget = CompactSpinBox(self)
            widget.setRange(*extra)
            widget.setValue(int(default))
        elif kind == 'choice':
            widget = QComboBox(self)
            for title, value in extra:
                widget.addItem(title, value)
        else:
            widget = QLineEdit(self)
            widget.setText(str(default))
        widget.setAccessibleName(self.tr(label))
        return widget

    def _addOptionRow(self, option) -> None:
        holder = QWidget(self)
        layout = QHBoxLayout(holder)
        layout.setContentsMargins(0, 0, 0, 0)
        use = QCheckBox(self.tr('Set'), holder)
        use.setAccessibleName(self.tr('Set %s') % option.name)
        if option.kind == 'bool':
            editor = QCheckBox(holder)
            editor.setChecked(bool(option.default))
        elif option.kind == 'enum':
            editor = QComboBox(holder)
            for value, text in option.choices:
                editor.addItem(f'{text} ({value})', value)
            index = editor.findData(int(option.default))
            editor.setCurrentIndex(max(0, index))
        elif option.is_length:
            # UXB3c. A length: shown and typed in the project display unit,
            # sent to Gmsh in model units.
            editor = ModelLengthBox(holder)
            editor.setModelValue(float(option.default))
        else:
            editor = QLineEdit(holder)
            editor.setText(str(option.default))
        editor.setToolTip(option.help)
        editor.setAccessibleName(option.name)
        layout.addWidget(use)
        layout.addWidget(editor, 1)
        if isinstance(editor, ModelLengthBox):
            unit = UnitLabel(display_unit.current(), holder)
            editor.unit_label = unit
            layout.addWidget(unit)
        self._option_widgets[option.name] = (use, editor, option)
        self._form.addRow(self._caption(option.label, holder), holder)

    def _caption(self, text: str, field) -> QLabel:
        caption = QLabel(text, self._form_host)
        caption.setWordWrap(True)
        caption.setBuddy(field)
        return caption

    def values(self) -> dict:
        """What the form says: arguments always, options only when ticked."""
        values: dict = {}
        for name, widget in self._argument_widgets.items():
            if not widget.isEnabled():
                continue            # a fixed field of Gmsh's window
            if isinstance(widget, QCheckBox):
                values[name] = widget.isChecked()
            elif isinstance(widget, QSpinBox):
                values[name] = widget.value()
            elif isinstance(widget, QComboBox):
                values[name] = widget.currentData()
            else:
                text = widget.text().strip()
                if name in ('angle', 'curve_angle', 'timeout'):
                    try:
                        values[name] = float(text)
                    except ValueError:
                        values[name] = text
                elif text or name not in ('entities', 'elements',
                                          'delete_edges'):
                    # DP-8813: S5 or 2:5 in the box, 2:5 in the run.
                    values[name] = (typed_as_stored(text)
                                    if name == 'entities' else text)
        for name, (use, editor, option) in self._option_widgets.items():
            if not use.isChecked():
                continue
            if isinstance(editor, QCheckBox):
                values[name] = 1 if editor.isChecked() else 0
            elif isinstance(editor, QComboBox):
                values[name] = editor.currentData()
            elif isinstance(editor, ModelLengthBox):
                values[name] = format_model_units(editor.modelValue())
            else:
                values[name] = editor.text().strip()
        return values

    def forgetCase(self) -> None:
        """DP-7933. The tags in the form are of the case that closed."""
        self._pick_line = None
        for widget in self._argument_widgets.values():
            if isinstance(widget, _PickLine):
                widget.setText('')
        self._status.setText('')

    # -- picking entities and elements (GM7) ---------------------------------- #

    def set_picker(self, picker) -> None:
        """Use *picker* (``pickFor`` / ``pickAccepted`` / ``status``) instead of
        the application's Pick tool."""
        if self._picker is not None:
            try:
                self._picker.pickAccepted.disconnect(self._onPicked)
            except (RuntimeError, TypeError):
                pass
        self._picker = picker
        picker.pickAccepted.connect(self._onPicked)

    def _pickTool(self):
        if self._picker is None:
            self.set_picker(SharedPick('gmsh.generate', parent=self))
        return self._picker

    #: DP-9348. ``()`` -> the page's shared Elements group, set by the page.
    elements_provider = None

    def _drawElements(self, line) -> bool:
        """Cells are picked on the element drawing. After a step-by-step
        run the session mesh is on screen without it: draw it, then pick.
        True when the pick waits for that."""
        if line.filter.currentData() != 'Cells' or mesh_on_screen():
            return False
        elements = self.elements_provider() if self.elements_provider else None
        if elements is None or not elements.sessionMeshShown():
            return False

        def drawn():
            elements.changed.disconnect(drawn)
            if self._pick_line is line:
                if mesh_on_screen():
                    self._startPick(line)
                else:
                    self._pick_line = None
                    self._status.setText(elements.notice())

        self._status.setText(self.tr('Drawing the elements to pick in…'))
        elements.changed.connect(drawn)
        elements.showElements()
        return True

    def _startPick(self, line) -> None:
        self._pick_line = line
        if self._drawElements(line):
            return
        tool = self._pickTool()
        if not tool.pickFor(line.filter.currentData()):
            self._pick_line = None
            self._status.setText(getattr(tool, 'status', lambda: '')()
                                 or self.tr('Nothing can be picked yet.'))
            return
        self._status.setText(self.tr('Pick in the viewport; Enter accepts.'))

    def _onPicked(self, chosen) -> None:
        line, self._pick_line = self._pick_line, None
        if line is None:
            return
        picked = [(int(e[0]), int(e[1])) for e in chosen]
        if line.elements and picked and all(d == 4 for d, _t in picked):
            # picked cells are element tags already (Plan 48 PK)
            text = actions.compress_tags([t for _d, t in picked])
            line.setText(text)
            self._status.setText(self.tr('%d elements picked.') % len(picked))
            return
        if not line.elements:
            line.setText(', '.join(f'{d}:{t}' for d, t in picked))
            self._status.setText(self.tr('%d picked.') % len(picked))
            return
        self._elementsOf(line, {'entities': [list(p) for p in picked]})

    def _findPoor(self, line, limit: float) -> bool:
        return self._elementsOf(line, {'below': limit})

    def _elementsOf(self, line, query: dict) -> bool:
        """Fill *line* with the tags the session lists for *query*; False
        (the reason in the status line) when it cannot start."""
        try:
            session = self.controller().session
        except Exception as error:                   # noqa: BLE001
            self._status.setText(display_unit.in_text(error))
            return False
        if session is None or not session.alive:
            self._status.setText(self.tr(
                'There is no mesh yet; generate one first.'))
            return False

        def work():
            try:
                answer = session.call('session.list_mesh_elements', **query)
                text = actions.compress_tags(answer.get('elements') or [])
                if answer.get('truncated'):
                    text += ' ...'
                self._bridge.filled.emit(line, text)
            except Exception as error:               # noqa: BLE001
                self._bridge.pickFailed.emit(str(error))

        threading.Thread(target=work, name='gmsh-elements',
                         daemon=True).start()
        return True

    def _onFilled(self, line, text: str) -> None:
        line.setText(text)
        self._status.setText(self.tr('%d element tags.') % (
            len(actions.element_tags(text.replace(' ...', ''))) if text
            else 0))

    def _onPickFailed(self, message: str) -> None:
        self._status.setText(display_unit.in_text(message))

    # -- running -------------------------------------------------------------- #

    def controller(self):
        """The open case's controller; a run in flight keeps its own.

        DP-7194. MEASURED live (1.1.16 5dae1f4f, ERE-1, lane RF5): the panel
        kept the first controller it was given, so on a second case in the
        same window the Stage table went on listing the sphere's 2D, 3D,
        Partition and Unpartition rows under the duct, and Run acted on the
        sphere's closed session ("there is no prepared geometry to mesh").
        The provider follows the case (WALK-2); the panel now asks it before
        every run and starts a fresh table when it answers another one.
        """
        if self.busy() and self._controller is not None:
            return self._controller
        current = self._provider()
        if current is not self._controller:
            self.followCase(current)
        return self._controller

    def followCase(self, controller) -> bool:
        """Hold *controller*; a different one than held starts a new table.

        The table and the status line are the record of what was run on the
        held controller's session, so they go with it; the stages the new
        controller already ran (over the local API, say) are listed.
        Answers whether anything changed. Refused while a run is in flight.
        """
        previous = self._controller
        if controller is previous or self.busy():
            return False
        self._controller = controller
        if previous is None and self._table.rowCount() == 0:
            return True                   # the first controller: nothing held
        self._running = None
        self._table.setRowCount(0)
        self._status.setText('')
        stages = getattr(getattr(controller, 'timeline', None), 'stages', None)
        for stage in stages if isinstance(stages, list) else ():
            self._addStageRow(stage)
        return True

    def chooseAction(self, action_id: str) -> bool:
        """Select *action_id* in the list; ``False`` when there is no such one."""
        index = self._action.findData(action_id)
        if index < 0:
            return False
        self._action.setCurrentIndex(index)
        return True

    def focusRun(self) -> None:
        self._run.setFocus(Qt.FocusReason.ShortcutFocusReason)

    #: The save of ``storeTyped`` on its way.
    _storing = None

    def busy(self) -> bool:
        return self._worker is not None and self._worker.is_alive()

    #: DP-8018. Stores what is typed in the window, as the commands of the
    #: case do before they start (``core/facade/typed_values.py``): awaited,
    #: it gives why it could not, or ''. The page that holds the panel sets it.
    storeTyped = None

    def runSelected(self) -> None:
        if self.busy() or self._storing:
            return
        run = (self.currentActionId(), self.values(),
               self._action.currentText())
        store = self.storeTyped() if self.storeTyped is not None else None
        if store is None:
            self.startRun(*run)
            return
        import asyncio

        async def stored_first():
            try:
                refusal = await store
            except Exception as error:               # noqa: BLE001
                refusal = str(error)
            finally:
                self._storing = None
                if isValid(self):
                    enable_in_place(self._run, not self.busy())
            if not isValid(self):                            # DP-8081
                return
            if refusal:
                self._status.setText(display_unit.in_text(refusal))
            else:
                self.startRun(*run)

        enable_in_place(self._run, False)
        self._storing = asyncio.ensure_future(stored_first())

    def startRun(self, action_id: str, values: dict, title: str) -> str:
        """Play *action_id* with *values* on the resident session.

        The one start of a run: the Run button, the digit keys and the local
        API all come here. Returns ``''`` when the run started, else the
        reason it did not (also shown in the status line).
        """
        if self.busy():
            return self.tr('%s is still running.') % self._action.currentText()
        try:
            controller = self.controller()
        except Exception as error:                   # noqa: BLE001
            self._status.setText(display_unit.in_text(error))
            return str(error)
        try:
            actions.plan(action_id, values)       # refuse before any wait
        except actions.ActionRefusal as error:
            self._status.setText(display_unit.in_text(error))
            return str(error)
        self._status.setText(self.tr('Running %s…') % title)
        # Plan 42 SG16 (D9): the action is a run -- Live run, Console, strip
        # and the one Cancel hear of it.
        self._handle = beginSessionAction(controller, title)
        self._job_id = getattr(self._handle, 'job_id', '')
        # DP-7189. What a failed run's row is made of: the stage the
        # controller recorded, if it got that far, else the action named.
        self._running = (action_id, title, self._timelineLength(controller))
        enable_in_place(self._run, False)
        enable_in_place(self._cancel, True)
        self._watchEscape(True)

        def work():
            try:
                self._bridge.finished.emit(controller.run(action_id, values))
            except Exception as error:               # noqa: BLE001
                self._bridge.failed.emit(str(error))

        self._worker = threading.Thread(target=work, name='gmsh-generate',
                                        daemon=True)
        self._worker.start()
        return ''

    # Plan 41 I-06: Escape aborts the run, as in Gmsh's own window.  It is an
    # application filter that exists only while a run does, not a shortcut: a
    # shortcut on Escape would be ambiguous with the console's find bar, and
    # the window's focus-mode exit already owns the key.  A key typed into a
    # text field or meant for an open popup is left to it.
    def _watchEscape(self, on: bool) -> None:
        app = QApplication.instance()
        if app is None:
            return
        if on:
            app.installEventFilter(self)
        else:
            app.removeEventFilter(self)

    def eventFilter(self, watched, event) -> bool:
        if (event.type() == QEvent.Type.KeyPress
                and event.key() == Qt.Key.Key_Escape
                and self._cancel.isEnabled() and self.window().isVisible()):
            if QApplication.activePopupWidget() is None and not isinstance(
                    QApplication.focusWidget(),
                    (QLineEdit, QAbstractSpinBox, QComboBox)):
                self.cancelRunning()
                return True
        return False

    def cancelRunning(self) -> None:
        # The one Cancel: the same route as the strip's (D9).
        handle = self._handle
        if handle is not None and handle.request_cancel():
            return
        controller = self._controller
        if controller is not None:
            getattr(controller, 'stop_recovering' if self._ending is not None
                    else 'cancel', controller.cancel)()

    def _finish(self) -> None:
        enable_in_place(self._run, True)
        self._stopped()

    def _stopped(self) -> None:
        enable_in_place(self._cancel, False)
        self._watchEscape(False)

    def _endHandle(self, ok: bool, message: str = '') -> str:
        handle, self._handle = self._handle, None
        return handle.finish(ok, message) if handle is not None else ''

    def _announce(self, outcome: str, stage) -> None:
        self.runEnded.emit({'outcome': outcome, 'stage': stage,
                            'message': self._status.text(),
                            'job_id': self._job_id})

    def _onFinished(self, stage) -> None:
        self._running = None
        # DP-8111. What Gmsh's side says gives its lengths in metres.
        notes = [display_unit.in_text(note[:1].upper() + note[1:])
                 for note in getattr(stage, 'notes', None) or ()]
        if stage.ok and notes and self._handle is not None:
            self._handle.outputs(notes)             # DP-8331: the Console
        outcome = self._endHandle(bool(stage.ok), stage.error or '')
        if outcome == 'cancelled':
            self._addStageRow(stage)
            self._recover(self.tr('%s: cancelled') % stage.title,
                          'cancelled', stage)
            return
        self._finish()
        self._addStageRow(stage)
        self._status.setText('. '.join((
            self.tr('%s: done in %.2f s') % (stage.title, stage.seconds),
            *(note.rstrip('. ') for note in notes[:-1]), *notes[-1:]))
            if stage.ok else display_unit.in_text(stage.error))
        self.stageFinished.emit(stage)
        self._announce('done' if stage.ok else 'failed', stage)

    #: What is said and announced once the model is back.
    _ending = None

    def _recover(self, message: str, outcome: str, stage) -> None:
        """Put the model back after a run that stopped, then end the run.

        DP-8042. A new session plays the whole log. MEASURED: done here it
        held the window for 7.9 s, so it has a thread of its own; Run is off
        until the model is there.

        DP-8452. It is a run of its own to whoever follows runs, and Cancel
        ends it (not Escape: a key held down would end both).
        """
        self._stopped()
        self._ending = (message, outcome, stage)
        controller = self._controller
        if controller is None:
            self._onRecovered('')
            return
        self._status.setText(
            self.tr('Cancelled, putting the model back…')
            if outcome == 'cancelled'
            else self.tr('The run stopped, putting the model back…'))
        from foammesh.core.facade.plan48.pa2_routes import begin_putting_back
        self._handle = begin_putting_back(controller)
        enable_in_place(self._cancel, True)

        def work():
            problem = ''
            try:
                controller.recover()
            except Exception as error:               # noqa: BLE001
                problem = str(error) or type(error).__name__
            self._bridge.recovered.emit(problem)

        self._worker = threading.Thread(target=work, name='gmsh-recover',
                                        daemon=True)
        self._worker.start()

    def _onRecovered(self, problem: str) -> None:
        from foammesh.core.facade.plan48.pa2_routes import ending
        (message, outcome, stage), self._ending = self._ending, None
        self._endHandle(not problem, problem)
        self._finish()
        if outcome == 'cancelled':
            message = ending(message, problem)
        elif problem:
            message = ' '.join((_sentence(message),
                                _sentence(problem[:1].upper() + problem[1:])))
        self._status.setText(display_unit.in_text(message))
        self._announce(outcome, stage)

    def _onFailed(self, message: str) -> None:
        outcome = self._endHandle(False, message)
        stage = self._failedStage(
            self.tr('cancelled') if outcome == 'cancelled' else message)
        if stage is not None:
            self._addStageRow(stage)
        if outcome == 'cancelled':
            self._recover(self.tr('Cancelled'), 'cancelled', stage)
        else:
            self._recover(message, 'failed', stage)

    @staticmethod
    def _timelineLength(controller) -> int:
        stages = getattr(getattr(controller, 'timeline', None), 'stages', None)
        return len(stages) if isinstance(stages, list) else 0

    def _failedStage(self, message: str):
        """DP-7189. The row of a run that ended in an exception.

        MEASURED in the manual round (lane G4, ERE-5, sphere at 0.2 m, after
        3D): Partition with 4 partitions added no row to the Stage table and
        the counts stayed, then Unpartition added its own. A run that ends
        in an error from Gmsh (rather than a refusal) reached the panel as
        a bare message: only the status line said it, and the table, which
        is the record of what was run, skipped it. The controller's timeline
        holds the failed stage; the table now shows it with its reason.
        """
        running = getattr(self, '_running', None)
        self._running = None
        if running is None:
            return None
        action_id, title, before = running
        stages = getattr(getattr(self._controller, 'timeline', None),
                         'stages', None)
        if isinstance(stages, list) and len(stages) > before \
                and stages[-1].action == action_id and not stages[-1].ok:
            stage = stages[-1]
        else:
            stage = actions.Stage(action_id, title, ok=False)
        stage.error = message or stage.error or self.tr('failed')
        return stage

    def _addStageRow(self, stage) -> None:
        row = self._table.rowCount()
        self._table.insertRow(row)
        nodes, elements, detail = self._stageCounts(stage.after)
        notes = getattr(stage, 'notes', None) or ()
        cells = [stage.title, f'{stage.seconds:.2f}', nodes, elements,
                 self.tr('ok') if stage.ok
                 else display_unit.in_text(stage.error)]
        for column, text in enumerate(cells):
            item = QTableWidgetItem(text)
            item.setFlags(item.flags() & ~Qt.ItemIsEditable)
            # DP-7194. A reason the column cuts ("session....") is read
            # whole on hover.
            item.setToolTip(detail if column == 3 and detail else
                            '\n'.join((text, *map(
                                display_unit.in_text, notes)))
                            if column == 4 and stage.ok else text)
            self._table.setItem(row, column, item)
        self._table.scrollToBottom()

    #: Names of the element dimensions, for the Elements cell's tooltip.
    _DIMENSION_NAMES = {'0': 'points', '1': 'lines', '2': 'surface',
                        '3': 'volume'}

    def _stageCounts(self, after) -> tuple:
        """``(nodes, elements, tooltip)`` of one stage, as the table shows them.

        DP-7222. The columns count the drawn mesh (the session's ``drawn``),
        the numbers the Mesh statistics line gives; every dimension's count,
        points and lines included, is in the Elements cell's tooltip. A
        stage from a session without ``drawn`` keeps the old sums.
        """
        if not after:
            return '', '', ''
        per_dim = {str(k): int(v) for k, v in
                   (after.get('elements') or {}).items()}
        detail = ', '.join(
            f'{per_dim[d]:,} {self._DIMENSION_NAMES.get(d, d)}'
            for d in sorted(per_dim) if per_dim[d])
        drawn = after.get('drawn')
        if isinstance(drawn, dict):
            return (f"{int(drawn.get('nodes', 0)):,}",
                    f"{int(drawn.get('elements', 0)):,}",
                    self.tr('Drawn: %s elements; every dimension: %s '
                            '(%s in all, %s nodes in the model)') % (
                        f"{int(drawn.get('elements', 0)):,}", detail,
                        f'{sum(per_dim.values()):,}',
                        f"{int(after.get('nodes', 0)):,}"))
        return (str(after.get('nodes', '')), str(sum(per_dim.values())),
                detail)

    def timelineRows(self) -> int:
        return self._table.rowCount()

    # -- the local API (Plan 48 PA2) ------------------------------------------ #

    def api(self):
        return self._api

    def statusText(self) -> str:
        return self._status.text()

    def cancelEnabled(self) -> bool:
        return self._cancel.isEnabled()

    def locked(self) -> bool:
        """True while a result-locked page holds this panel read-only."""
        owner = self.parent()
        while owner is not None:
            is_read_only = getattr(owner, 'isReadOnly', None)
            try:
                if callable(is_read_only) and is_read_only():
                    return True
            except Exception:                        # noqa: BLE001
                pass
            owner = owner.parent()
        return False

    def timelineCells(self) -> list:
        """The stage timeline as the table shows it: a list of text rows."""
        return [[self._table.item(r, c).text() if self._table.item(r, c)
                 else '' for c in range(self._table.columnCount())]
                for r in range(self._table.rowCount())]

    def setValues(self, action_id: str, values: dict) -> bool:
        """Put *values* in the form of *action_id* as a person would.

        The form starts from the action's defaults; arguments are set, and
        an option is ticked and set. ``False`` when there is no such action.
        """
        if not self.chooseAction(action_id):
            return False
        self._rebuildForm()
        values = values or {}
        # Arguments first (the algorithm decides which options are active),
        # whatever order the caller listed them in (DP-4872).
        for name, value in values.items():
            widget = self._argument_widgets.get(name)
            if widget is not None:
                self._setArgument(name, widget, value)
        for name, value in values.items():
            held = self._option_widgets.get(name)
            if held is not None and name not in self._argument_widgets:
                self._setOption(*held, value)
        return True

    def _setArgument(self, name, widget, value) -> None:
        if not widget.isEnabled():
            return                      # a fixed field of Gmsh's window
        if isinstance(widget, QCheckBox):
            widget.setChecked(bool(value))
        elif isinstance(widget, QSpinBox):
            widget.setValue(int(value))
        elif isinstance(widget, QComboBox):
            widget.setCurrentIndex(max(0, widget.findData(value)))
        else:
            if name in ('entities', 'elements') and not isinstance(
                    value, str):
                value = (actions.compress_tags(value) if name == 'elements'
                         else ', '.join(f'{d}:{t}' for d, t in value))
            widget.setText(str(value))

    def _setOption(self, use, editor, option, value) -> None:
        if not use.isEnabled():
            return
        use.setChecked(True)
        if isinstance(editor, QCheckBox):
            editor.setChecked(bool(int(value)))
        elif isinstance(editor, QComboBox):
            editor.setCurrentIndex(max(0, editor.findData(int(value))))
        elif isinstance(editor, ModelLengthBox):
            editor.setModelValue(float(value))
        else:
            editor.setText(str(value))

    def registerApi(self) -> bool:
        """Tell the case session this panel is in a window (idempotent)."""
        from foammesh.core.facade.plan48 import pa2_routes

        session = pa2_routes.case_session_of()
        if session is None:
            return False
        pa2_routes.register(session, pa2_routes.GENERATE_ATTRIBUTE,
                            self._api)
        if not getattr(self, '_apiBound', False):
            self._apiBound = True
            self.destroyed.connect(
                lambda *_a, s=session, a=self._api: pa2_routes.unregister(
                    s, pa2_routes.GENERATE_ATTRIBUTE, a))
        return True

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self.registerApi()


class GenerateApi:
    """What the Generate panel does for the local API.

    A run is the panel's own: the form is filled, the run is started by the
    same code as the Run button and the digit keys, and it ends in the same
    status line, timeline row and session action (so ``job.cancel_active``
    reaches it). Methods refuse with ``ValueError(reason)``.
    """

    def __init__(self, panel):
        self._panel = panel

    def _gui(self, function, *args):
        from foammesh.view.gmsh_tools.window_actions import on_gui_thread
        return on_gui_thread(function, *args)

    def run(self, action_id: str, values: dict, timeout: float = 24 * 3600.0):
        """Run one action and wait for it; the dict ``runEnded`` carried."""
        import time
        from PySide6.QtCore import QCoreApplication, QThread

        done = threading.Event()
        box: dict = {}

        def ended(info):
            box['info'] = info
            done.set()

        def start():
            panel = self._panel
            if panel.locked():
                raise ValueError(panel.tr('Locked — unlock to edit'))
            if panel.busy():
                raise ValueError(panel.tr('%s is still running.')
                                 % panel._action.currentText())
            if not panel.setValues(action_id, values):
                raise ValueError(f'"{action_id}" is not a Generate action')
            panel.runEnded.connect(ended)
            reason = panel.startRun(action_id, values,
                                    panel._action.currentText())
            if reason:
                panel.runEnded.disconnect(ended)
                raise ValueError(reason)

        self._gui(start)
        application = QCoreApplication.instance()
        on_gui = (application is not None
                  and QThread.currentThread() is application.thread())
        end = time.monotonic() + timeout
        try:
            while not done.is_set() and time.monotonic() < end:
                if on_gui:
                    application.processEvents()
                done.wait(0.01)
        finally:
            try:
                self._gui(self._panel.runEnded.disconnect, ended)
            except (RuntimeError, TypeError):
                pass
        if 'info' not in box:
            raise ValueError('the run did not finish in time')
        return box['info']

    def state(self) -> dict:
        def read():
            panel = self._panel
            return {'running': panel.busy(), 'status': panel.statusText(),
                    'action': panel.currentActionId(),
                    'help': panel._help.text(),
                    'values': panel.values(),
                    'cancel_enabled': panel.cancelEnabled(),
                    'run_enabled': panel._run.isEnabled(),
                    'locked': panel.locked(),
                    'timeline': panel.timelineCells()}
        return self._gui(read)

    def _line(self, argument):
        line = self._panel._argument_widgets.get(argument)
        if not isinstance(line, _PickLine):
            raise ValueError(
                'the chosen action (%s) has no %s list to pick'
                % (self._panel.currentActionId(), argument))
        return line

    def pick(self, argument: str, filter_name=None) -> dict:
        """The Pick button of the entity or element list of the form."""
        def run():
            panel = self._panel
            line = self._line(argument)
            if filter_name:
                index = line.filter.findData(filter_name)
                if index < 0:
                    raise ValueError('pick filter %r is not one of %s'
                                     % (filter_name, ', '.join(
                                         line.filter.itemData(i) for i in
                                         range(line.filter.count()))))
                line.filter.setCurrentIndex(index)
            panel._startPick(line)
            if panel._pick_line is not line:
                raise ValueError(panel.statusText())
            return {'status': panel.statusText(),
                    'filter': line.filter.currentData()}
        return self._gui(run)

    def poor(self, below=None, timeout: float = 600.0) -> dict:
        """The Poor button: the tags of the elements below a quality."""
        import time
        from PySide6.QtCore import QCoreApplication, QThread

        done = threading.Event()
        box: dict = {}

        def filled(line, text):
            box['text'] = text
            done.set()

        def failed(message):
            box['error'] = message
            done.set()

        def start():
            panel = self._panel
            line = self._line('elements')
            if line.below is None:
                raise ValueError('the chosen action has no Poor button')
            if below is not None:
                line.below.setText(str(below))
            panel._bridge.filled.connect(filled)
            panel._bridge.pickFailed.connect(failed)
            if not panel._findPoor(line, line.poorLimit()):
                panel._bridge.filled.disconnect(filled)
                panel._bridge.pickFailed.disconnect(failed)
                raise ValueError(panel.statusText())

        self._gui(start)
        application = QCoreApplication.instance()
        on_gui = (application is not None
                  and QThread.currentThread() is application.thread())
        end = time.monotonic() + timeout
        try:
            while not done.is_set() and time.monotonic() < end:
                if on_gui:
                    application.processEvents()
                done.wait(0.01)
        finally:
            def drop():
                for signal, slot in ((self._panel._bridge.filled, filled),
                                     (self._panel._bridge.pickFailed,
                                      failed)):
                    try:
                        signal.disconnect(slot)
                    except (RuntimeError, TypeError):
                        pass
            self._gui(drop)
        if 'error' in box:
            raise ValueError(box['error'])
        if 'text' not in box:
            raise ValueError('the element search did not finish in time')

        def read():
            return {'text': box['text'], 'status': self._panel.statusText()}
        return self._gui(read)

