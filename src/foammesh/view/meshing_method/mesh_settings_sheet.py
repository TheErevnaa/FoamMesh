"""Plan 54 W1: the Mesh settings sheet (Q12 a, Q13 a; R0 decisions 3-6).

One sheet, shown when a project is made and reopened any time from the
header in the title bar row:

* the route as a fact (``meshSettingsRouteFact``) with **Change mesher…**
  (``meshSettingsChangeMesher``), which asks for the target and the mesher
  (:class:`RouteDialog`, the start sheet's rows) and hands them to the
  window's ``changeMesher`` (section 5);
* Mesh size and Physics preset (``MeshSizePage``: the same fields the sizing
  step shows, ``mesh.size_preset`` and ``mesh.physics_preset``);
* no Mode and cores rows: those are the header's cores control only
  (user, 2026-12-10, "this is duplication"); the sheet reads the same
  machine values to decide whether Advanced is offered;
* Advanced (``meshSettingsAdvanced``), for snappyHexMesh in Parallel mode:
  the decomposition and keep-whole settings and the weight field, and
  *Change core count of the mesh…* when a decomposed mesh exists
  (``ExecutionAdvancedPage``);
* *Show Mesh settings when a project opens* (``meshSettingsShowOnOpen``),
  off by default.

:class:`StartMeshSettingsRows` puts the mesh size, physics preset, mode and
cores rows on the start sheet (File → New), where there is no case yet;
:func:`apply_start_settings` writes them into the case once it is made.
Nothing here writes a file (AF8): the case through the facade, the machine's
values through the app settings store.
"""
from __future__ import annotations

from PySide6.QtCore import QTimer, Signal
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFormLayout, QHBoxLayout,
    QLabel, QPushButton, QScrollArea, QVBoxLayout, QWidget)

from foammesh.support.weak_slot import weak_slot
from foammesh.view.meshing_method import resources as machine
from foammesh.view.widgets.limited_inputs import LimitedNumber

#: The levels the start sheet offers (Custom comes from a typed size).
SIZE_LEVELS = ('coarse', 'medium', 'fine')
SIZE_FIELD = 'mesh.size_preset'
PHYSICS_FIELD = 'mesh.physics_preset'
ENGINE_FIELD = 'mesh.engine'
TARGET_FIELD = 'mesh.target_solver'


def _value(value) -> str:
    text = str(getattr(value, 'value', value) or '')
    return text.rsplit('.', 1)[-1].lower()


def case_route(client) -> dict:
    """``{engine_id, target_solver, size_preset}`` of the open case."""
    try:
        values = client.field_values((ENGINE_FIELD, TARGET_FIELD, SIZE_FIELD))
    except Exception:                                        # noqa: BLE001
        return {'engine_id': '', 'target_solver': '', 'size_preset': ''}
    return {'engine_id': _value(values.get(ENGINE_FIELD)),
            'target_solver': _value(values.get(TARGET_FIELD)),
            'size_preset': _value(values.get(SIZE_FIELD))}


class ResourcesRows(QWidget):
    """Mode and cores, as two rows of a form; this machine's values."""

    changed = Signal(dict)
    statusMessage = Signal(str)

    def __init__(self, form: QFormLayout, parent, *, settings=None,
                 store: bool = True, prefix: str = 'meshSettingsSheet',
                 initial: machine.Resources | None = None):
        super().__init__(parent)
        self.hide()
        self._settings = settings
        self._store = store
        self._syncing = False
        self._engine = 'snappy'
        self._mode = QComboBox(parent)
        self._mode.setObjectName(f'{prefix}Mode')
        self._mode.setAccessibleName(self.tr('Mode'))
        for key in machine.MODES:
            self._mode.addItem(self.tr(machine.MODE_TITLES[key]), key)
        self._cores = LimitedNumber(
            parent, minimum=1, maximum=float(machine.machine_cores()),
            value=1, decimals=0, step=1)
        self._cores.setObjectName(f'{prefix}Cores')
        self._cores.setAccessibleName(self.tr('Cores'))
        self._basis = QLabel(parent)
        self._basis.setObjectName(f'{prefix}Basis')
        self._basis.setWordWrap(True)
        self._basis.setProperty('foammeshTone', 'muted')
        form.addRow(self.tr('Mode'), self._mode)
        form.addRow(self.tr('Cores'), self._cores)
        form.addRow(self._basis)
        self._held = initial or machine.current(settings)
        self._show(self._held)
        self._mode.currentIndexChanged.connect(self._edited)
        self._cores.valueChanged.connect(self._edited)

    def setEngine(self, engine_id: str) -> None:
        self._engine = str(engine_id or 'snappy')
        self._show(self.resources())

    def resources(self) -> machine.Resources:
        return machine.current(self._settings) if self._store else self._held

    def refresh(self) -> None:
        self._show(self.resources())

    def _show(self, held: machine.Resources) -> None:
        self._syncing = True
        try:
            index = self._mode.findData(held.mode)
            self._mode.setCurrentIndex(max(index, 0))
            shown = machine.count(held, self._engine, of_case=self._store)
            self._cores.setValue(float(min(shown, self._cores.maximum())))
            self._cores.setEnabled(held.mode == 'parallel')
        finally:
            self._syncing = False
        self._basis.setText(machine.basis_line(
            held, self._engine, of_case=self._store))
        self._basis.setToolTip(machine.tooltip(
            held, self._engine, of_case=self._store))

    def _edited(self, *_):
        if self._syncing:
            return
        mode = self._mode.currentData() or 'auto'
        cores = int(self._cores.value()) if mode == 'parallel' else 0
        self.setResources(mode, cores)

    def setResources(self, mode: str, cores: int = 0) -> dict:
        mode = machine.normal_mode(mode)
        cores = max(0, int(cores or 0)) if mode == 'parallel' else 0
        if mode == 'parallel' and cores < 1:
            raise ValueError('a parallel run needs at least one core')
        wanted, note = machine.lowered(machine.Resources(mode, cores))
        self._held = wanted
        if self._store:
            machine.store(wanted, self._settings)
        self._show(wanted)
        if note:
            self.statusMessage.emit(note)
        self.changed.emit(wanted.as_dict())
        return {**wanted.as_dict(), 'note': note}


class StartMeshSettingsRows(QWidget):
    """Mesh size, physics preset, mode and cores on the start sheet.

    There is no case yet, so these are plain choices, written by
    :func:`apply_start_settings` once the case is made. The mesh size is a
    level, Medium by default ("no numbers yet: they come from the geometry").
    """

    def __init__(self, form: QFormLayout, row: int, parent, *,
                 settings=None):
        super().__init__(parent)
        self.hide()
        from foammesh.core.naming import humanise_option
        from foammesh.core.presets import preset_titles
        self._size = QComboBox(parent)
        self._size.setObjectName('startMeshSize')
        self._size.setAccessibleName(self.tr('Mesh size'))
        for level in SIZE_LEVELS:
            self._size.addItem(self.tr(humanise_option(level)), level)
        self._size.setCurrentIndex(SIZE_LEVELS.index('medium'))
        self._size.setToolTip(self.tr(
            'How fine the mesh is. The numbers come from the geometry and '
            'are shown on the sizing step, where the level can be changed.'))
        self._physics = QComboBox(parent)
        self._physics.setObjectName('startPhysicsPreset')
        self._physics.setAccessibleName(self.tr('Physics preset'))
        self._physics.addItem(self.tr('None'), 'none')
        for key, title in preset_titles().items():
            self._physics.addItem(title, key)
        self._physics.setToolTip(self.tr(
            'Fills in the settings for this kind of problem when the project '
            'is created. Every one of them can be changed on its step. With '
            'snappyHexMesh, set wall layers on the Layers step.'))  # DP-9398
        form.insertRow(row, self.tr('Mesh size'), self._size)
        form.insertRow(row + 1, self.tr('Physics preset'), self._physics)
        # Mode and cores: the machine's values, filled from the last
        # project's; stored when the case is made, not before.
        tail = QFormLayout()
        holder = QWidget(parent)
        holder.setObjectName('startResources')
        holder.setLayout(tail)
        tail.setContentsMargins(0, 0, 0, 0)
        self._resources = ResourcesRows(
            tail, holder, settings=settings, store=False, prefix='start')
        form.insertRow(row + 2, self.tr('Resources'), holder)

    def values(self) -> dict:
        held = self._resources.resources()
        return {'size_preset': self._size.currentData() or 'medium',
                'physics_preset': self._physics.currentData() or 'none',
                'mode': held.mode, 'cores': held.cores}

    def setValues(self, *, size_preset=None, physics_preset=None,
                  mode=None, cores=None) -> None:
        """Choose rows as a person does (tests, the local API)."""
        if size_preset is not None:
            index = self._size.findData(str(size_preset))
            if index < 0:
                raise ValueError(f'{size_preset} is not a mesh size level')
            self._size.setCurrentIndex(index)
        if physics_preset is not None:
            index = self._physics.findData(str(physics_preset or 'none'))
            if index < 0:
                raise ValueError(f'{physics_preset} is not a physics preset')
            self._physics.setCurrentIndex(index)
        if mode is not None:
            self._resources.setResources(mode, cores or 0)


async def apply_start_settings(client, values: dict | None,
                               settings=None, *, told=None) -> str:
    """Write the start sheet's choices once the case exists; '' or why not.

    Mesh size and physics preset are the case's (``configuration.patch``);
    mode and cores are this machine's (the app settings). DP-7645 (user,
    2026-12-23): the preset chosen for a new project fills its settings in,
    as Apply preset does; a refusal leaves the choice stored and is said.
    DP-7878: *told*, a dict, gets ``physics_preset`` with what was filled in
    or why not, as ``POST /cases:create`` answers it.
    """
    if not values:
        return ''
    held = machine.Resources(machine.normal_mode(values.get('mode')),
                             int(values.get('cores') or 0))
    machine.store(machine.lowered(held)[0], settings)
    patch = {}
    if values.get('size_preset'):
        patch[SIZE_FIELD] = str(values['size_preset'])
    if values.get('physics_preset') and values['physics_preset'] != 'none':
        patch[PHYSICS_FIELD] = str(values['physics_preset'])
    if not patch or client is None:
        return ''
    preset = {'preset': patch.get(PHYSICS_FIELD), 'filled': {}, 'refusal': ''}
    if told is not None and preset['preset']:
        told['physics_preset'] = preset
    try:
        await client.run('configuration.patch', {'patch': patch})
    except Exception as error:                               # noqa: BLE001
        preset['refusal'] = str(error)
        return f'The mesh size could not be set: {error}'
    if PHYSICS_FIELD not in patch:
        return ''
    from foammesh.core.mesh.fluid_domain import own_fluid
    from foammesh.core.presets import (plan_for_case, preset_titles,
                                      read_filled, remember_filled)
    key = patch[PHYSICS_FIELD]
    try:
        plan = plan_for_case(
            key, client.field_values,
            lambda field_id: client.descriptor(field_id).default,
            read_filled(_case_path(client)),
            own_fluid(client.configuration()))
        if plan.fill:
            await client.run('configuration.patch',
                             {'patch': dict(plan.fill)})
            remember_filled(_case_path(client), plan.fill)
        preset['filled'] = dict(plan.fill)
    except Exception as error:                               # noqa: BLE001
        preset['refusal'] = str(error)
        return (f'The settings of the preset {preset_titles()[key]} could '
                f'not be filled in: {error}')
    return ''


def _case_path(client):
    try:
        return client.session().case_path
    except Exception:                                       # noqa: BLE001
        return None


class RouteDialog(QDialog):
    """Target and mesher, asked with the start sheet's own rows.

    Used by Change mesher… and, once, by a case made before this build that
    has no target or mesher yet (R0 decision 12).
    """

    def __init__(self, parent, title: str, note: str = '', route=None, *,
                 probe=None):
        super().__init__(parent)
        self.setObjectName('meshRouteDialog')
        self.setWindowTitle(title)
        layout = QVBoxLayout(self)
        if note:
            text = QLabel(note, self)
            text.setObjectName('meshRouteNote')
            text.setWordWrap(True)
            layout.addWidget(text)
        form = QFormLayout()
        holder = QWidget(self)
        holder.setLayout(form)
        layout.addWidget(holder)
        from widgets.new_project_route import ProjectRouteRows
        options = {'probe': probe} if probe is not None else {}
        self._rows = ProjectRouteRows(form, 0, route, **options)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel, self)
        buttons.setObjectName('meshRouteButtons')
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def rows(self):
        return self._rows

    def route(self):
        return self._rows.route()

    def showEvent(self, event):
        super().showEvent(event)
        if not self._rows._probeStarted:
            self._rows.startProbes()


#: The Mesh settings sheet's width; it widens only for what it holds.
WIDTH = 520


class MeshSettingsSheet(QDialog):
    """Mesh settings…, from the header."""

    #: Change mesher… was answered: ``(engine_id, target_solver)``.
    changeMesherRequested = Signal(str, str)
    #: DP-7799. Change mesher… was pressed when it cannot be done: why.
    changeRefused = Signal(str)
    statusMessage = Signal(str)

    def __init__(self, client, parent=None, *, settings=None, probe=None,
                 refusal=None):
        """``refusal()`` answers why the mesher cannot be changed at this
        moment, or ''."""
        super().__init__(parent)
        self._client = client
        self._refusal = refusal
        self._settings = settings
        self._probe = probe
        self._route = {'engine_id': '', 'target_solver': '',
                       'size_preset': ''}
        self.setObjectName('meshSettingsSheet')
        self.setWindowTitle(self.tr('Mesh settings'))
        self.setModal(False)
        outer = QVBoxLayout(self)
        scroll = QScrollArea(self)
        self._scroll = scroll
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        body = QWidget(scroll)
        layout = QVBoxLayout(body)
        scroll.setWidget(body)
        outer.addWidget(scroll, 1)

        # -- the route, as a fact ------------------------------------------ #
        row = QHBoxLayout()
        self._fact = QLabel(body)
        self._fact.setObjectName('meshSettingsRouteFact')
        self._fact.setWordWrap(True)
        row.addWidget(self._fact, 1)
        self._change = QPushButton(self.tr('Change mesher…'), body)
        self._change.setObjectName('meshSettingsChangeMesher')
        self._change.setAutoDefault(False)
        self._change.edited_fields = ('mesh.engine', 'mesh.target_solver')
        self._change.setToolTip(self.tr(
            'Change the target or the mesher. In a project the change is '
            'made in a new version; the settings both meshers share are '
            'kept.'))
        self._change.clicked.connect(
            lambda _checked=False: self.pressChangeMesher())
        row.addWidget(self._change)
        layout.addLayout(row)

        # -- mesh size and physics preset ---------------------------------- #
        from foammesh.view.meshing_method.size_page import MeshSizePage
        self._size = MeshSizePage(client, body)
        self._size.setEmbedded(True)
        layout.addWidget(self._size)

        # Mode and cores are the header's cores control only (user,
        # 2026-12-10): this sheet reads the machine values, never shows them.
        self._engine = 'snappy'

        # -- Advanced: snappyHexMesh + Parallel ----------------------------- #
        from foammesh.view.widgets.folder_header import FolderHeader
        from foammesh.view.workflow_controls.field_group_page import (
            ExecutionAdvancedPage)
        self._advancedHeader = FolderHeader(self.tr('Advanced'), body)
        self._advancedHeader.setObjectName('meshSettingsAdvanced')
        self._advancedHeader.setChecked(False)
        self._advanced = ExecutionAdvancedPage(client, body)
        self._advanced.setEmbedded(True)
        self._advanced.setObjectName('meshSettingsAdvancedPage')
        self._advancedHeader.setContents(self._advanced)
        layout.addWidget(self._advancedHeader)
        self._advancedHeader.toggled.connect(
            lambda _open: QTimer.singleShot(0, self, weak_slot(self.fitToContents)))
        self._advanced.rowsChanged.connect(
            lambda: QTimer.singleShot(0, self, weak_slot(self.fitToContents)))
        layout.addWidget(self._advanced)

        self._showOnOpen = QCheckBox(
            self.tr('Show Mesh settings when a project opens'), body)
        self._showOnOpen.setObjectName('meshSettingsShowOnOpen')
        getter = getattr(settings, 'getShowMeshSettingsOnOpen', None)
        self._showOnOpen.setChecked(bool(getter()) if callable(getter)
                                    else False)
        self._showOnOpen.toggled.connect(self._showOnOpenToggled)
        layout.addWidget(self._showOnOpen)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close,
                                   self)
        buttons.setObjectName('meshSettingsButtons')
        buttons.rejected.connect(self.reject)
        outer.addWidget(buttons)
        self._body = body
        self.refresh()
        self.fitToContents()

    # -- reading the case --------------------------------------------------- #

    def refresh(self) -> None:
        self._route = case_route(self._client)
        engine = self._route['engine_id']
        from foammesh.core.case import route as routes
        parts = []
        if self._route['target_solver'] in routes.TARGETS:
            parts.append(self.tr('Target: {0}').format(
                routes.target_name(self._route['target_solver'])))
        if engine in routes.MESHERS:
            parts.append(self.tr('Mesher: {0}').format(
                routes.display_name(engine)))
        self._fact.setText(' · '.join(parts))
        try:
            self._size.reload(discard_pending=False)
        except Exception:                                    # noqa: BLE001
            pass
        self._engine = engine or 'snappy'
        self._advanced.setEngine(engine)
        try:
            self._advanced.reload(discard_pending=False)
        except Exception:                                    # noqa: BLE001
            pass
        self._syncAdvanced()

    def resources(self) -> machine.Resources:
        """This machine's mode and cores, as the header's control holds them."""
        return machine.current(self._settings)

    def fitToContents(self) -> None:
        """As tall as what it shows (user, 2026-12-10: "make the dialog
        short"), no taller than the screen; the scroll area takes over when
        Advanced opens past that."""
        outer = self.layout()
        margins = outer.contentsMargins()
        frame = 2 * self._scroll.frameWidth()
        width = max(WIDTH, self._body.minimumSizeHint().width() + frame
                    + margins.left() + margins.right())
        inner = width - frame - margins.left() - margins.right()
        body = self._body.layout()
        tall = (body.heightForWidth(inner) if body.hasHeightForWidth()
                else self._body.sizeHint().height())
        buttons = self.findChild(QDialogButtonBox, 'meshSettingsButtons')
        wanted = (max(tall, self._body.sizeHint().height()) + frame
                  + outer.spacing() + buttons.sizeHint().height()
                  + margins.top() + margins.bottom())
        screen = self.screen()
        if screen is not None:
            wanted = min(wanted, int(screen.availableGeometry().height() * 0.9))
        self.resize(width, wanted)

    def _syncAdvanced(self) -> None:
        mode = self.resources().mode
        self._advanced.setMachineCores(
            machine.count(self.resources(), 'snappy')
            if mode == 'parallel' else 0)
        self._advanced.setMachineMode(mode)
        shown = self.advancedOffered()
        self._advancedHeader.setVisible(shown)
        self._advanced.setVisible(shown and self._advancedHeader.isChecked())

    def advancedOffered(self) -> bool:
        """R0 decision 4: snappyHexMesh in Parallel mode."""
        # Through the engine context's rule, never a name compared here
        # (Plan 42 SG1).
        from foammesh.view.engine_context import WHEN_SNAPPY, engine_holds
        return (engine_holds(self._route.get('engine_id'), *WHEN_SNAPPY)
                and self.resources().mode == 'parallel')

    def _showOnOpenToggled(self, shown: bool) -> None:
        setter = getattr(self._settings, 'setShowMeshSettingsOnOpen', None)
        if callable(setter):
            setter(bool(shown))

    # -- controls, as a person presses them ---------------------------------- #

    def sizePage(self):
        return self._size

    def advancedPage(self):
        return self._advanced

    def advancedHeader(self):
        return self._advancedHeader

    def showOnOpenBox(self) -> QCheckBox:
        return self._showOnOpen

    def routeFact(self) -> str:
        return self._fact.text()

    def routeDialog(self):
        """The Change mesher… dialog open now, or None."""
        return getattr(self, '_routeDialog', None)

    def pressChangeMesher(self, route=None) -> bool:
        """Change mesher…: asks for the target and the mesher, then hands
        the pair to the window. The dialog is opened, not run (Plan 50
        IP19: no nested event loop). With *route* given (the local API)
        nothing is asked and the pair is handed over at once."""
        refused = str(self._refusal() or '') if self._refusal else ''
        if refused:
            if route is not None:
                raise LookupError(refused)
            self.changeRefused.emit(refused)
            return False
        if route is not None:
            return self._handOver(route)
        dialog = RouteDialog(
            self, self.tr('Change mesher'),
            self.tr('Choose the target and the mesher. What both meshers '
                    'share is kept; what the mesher made is made again.'),
            {'engine_id': self._route.get('engine_id'),
             'target_solver': self._route.get('target_solver')},
            probe=self._probe)
        self._routeDialog = dialog
        dialog.accepted.connect(lambda: self._handOver(dialog.route()))
        dialog.finished.connect(lambda _code: setattr(
            self, '_routeDialog', None))
        dialog.open()
        return True

    def _handOver(self, chosen) -> bool:
        if chosen is None:
            return False
        if isinstance(chosen, dict):
            engine = chosen.get('engine_id')
            target = chosen.get('target_solver')
        else:
            engine, target = chosen.engine_id, chosen.target_solver
        from foammesh.core.case import route as routes
        named = str(engine or '')
        engine = str(engine or self._route.get('engine_id') or '')
        target = str(target or self._route.get('target_solver') or '')
        reason = routes.refusal(engine, target)
        if reason and named:
            raise ValueError(reason)
        if reason:      # SU2 alone takes the mesher that serves it
            engine = routes.resolve(None, target).engine_id
        if (engine == self._route.get('engine_id')
                and target == self._route.get('target_solver')):
            self.statusMessage.emit(self.tr(
                'The target is already {0} and the mesher {1}. Nothing '
                'changes.').format(routes.target_name(target),
                                   routes.display_name(engine)))
            return False
        self.changeMesherRequested.emit(engine, target)
        return True

    def readout(self) -> dict:
        held = self.resources()
        return {'shown': self.isVisible(),
                'route_fact': self.routeFact(),
                **self._route,
                'physics_preset': self._size.presetState()['preset'],
                'mode': held.mode, 'cores': held.cores,
                'advanced_offered': self.advancedOffered(),
                'advanced_open': self._advancedHeader.isChecked(),
                'advanced_fields': list(self._advanced.shownFieldIds())
                if self.advancedOffered() else [],
                'redistribute_shown':
                    not self._advanced._redistribute_button.isHidden()
                    if self.advancedOffered() else False,
                'show_on_open': self._showOnOpen.isChecked()}


OLD_CASE_NOTE = (
    'This case was made before the target and the mesher were chosen when a '
    'case is made. Choose them once; every later step belongs to the '
    'mesher.')


#: DP-6982. The open question's object name: the window closes it with the
#: case.
ROUTE_QUESTION_NAME = 'meshRouteOldCaseDialog'


def dismiss_route_question(window) -> bool:
    """DP-6982. Close an open "Target and mesher" question without an
    answer (its case closed, or got its mesher another way). Returns whether
    one was open."""
    from PySide6.QtWidgets import QDialog as _Dialog
    found = False
    children = getattr(window, 'findChildren', None)
    if not callable(children):
        return False
    for dialog in children(_Dialog, ROUTE_QUESTION_NAME):
        if dialog.isVisible():
            found = True
            dialog.reject()
    return found


async def ask_route_for_old_case(window, *, route=None, probe=None,
                                 still_asked=None) -> dict:
    """R0 decision 12. A case with no mesher (``unselected``, an old case)
    is asked, once, for its target and mesher with the start sheet's rows.

    ``still_asked`` (DP-6982): read every second while the box is open;
    once it answers False (the case got its mesher another way, or closed)
    the box closes unanswered (``superseded``), so no question is left over
    a case that no longer has it, holding the window open.

    ``route`` answers without a box (the local API, tests). The answer is
    applied by the window's Change mesher… door, here and with no question
    (``new_version=False``). Returns ``{'changed', 'engine_id',
    'target_solver', 'cancelled'}``.
    """
    import asyncio
    if route is None:
        dialog = RouteDialog(window, window.tr('Target and mesher'),
                             window.tr(OLD_CASE_NOTE), probe=probe)
        dialog.setObjectName(ROUTE_QUESTION_NAME)
        loop = asyncio.get_event_loop()
        answered = loop.create_future()
        superseded = []

        def done(result):
            if not answered.done():
                answered.set_result(result)
        dialog.finished.connect(done)
        watch = None
        if still_asked is not None:
            from PySide6.QtCore import QTimer

            def check():
                try:
                    wanted = bool(still_asked())
                except Exception:                            # noqa: BLE001
                    wanted = True
                if not wanted and dialog.isVisible():
                    superseded.append(True)
                    dialog.reject()
            watch = QTimer(dialog)
            watch.setInterval(1000)
            watch.timeout.connect(check)
            watch.start()
        dialog.open()
        result = await answered
        if watch is not None:
            watch.stop()
        chosen = dialog.route()
        dialog.deleteLater()
        if result != QDialog.DialogCode.Accepted:
            return {'changed': False, 'cancelled': True,
                    'superseded': bool(superseded),
                    'engine_id': '', 'target_solver': ''}
        engine_id, target = chosen.engine_id, chosen.target_solver
    else:
        engine_id = str(getattr(route, 'engine_id', None)
                        or route.get('engine_id') or '')
        target = str(getattr(route, 'target_solver', None)
                     or route.get('target_solver') or '')
    answer = await window.changeMesher(
        engine_id, new_version=False, target_solver=target)
    return {'changed': bool(answer.get('changed')),
            'cancelled': bool(answer.get('cancelled')),
            'engine_id': engine_id, 'target_solver': target}
