"""Pick entities in the viewport and group them (Plan 41 GN4).

The panel is Gmsh's Geometry > Physical groups and Coherence, with the
selection done on the model in the viewport instead of in a message line:

* a selection filter (Points, Curves, Surfaces, Volumes);
* **Pick**: hover highlights, a click picks, shift-click extends, Enter (or
  ``e``) accepts, Escape (or ``q``) aborts; the picked entities are chips;
* a table of the physical groups with add, set members, rename and remove;
* **Coherence** (remove duplicate entities) and the **Entity labels** toggle.

The session work (importing, reading the entities, the group calls) runs on a
worker thread; the picking itself is the viewport's and never waits on Gmsh.
"""
from __future__ import annotations

import threading

import shiboken6
from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView, QButtonGroup, QCheckBox, QComboBox, QHBoxLayout,
    QHeaderView,
    QLineEdit, QListWidget, QPushButton, QTableWidget,
    QTableWidgetItem, QVBoxLayout, QWidget,
)

from foammesh.core import display_unit
from foammesh.core.gmsh import session_entities as entities
from foammesh.core.naming import humanise_option
from foammesh.core.selection import SelectionKind, mesh_on_screen as _on_screen
from foammesh.core.selection.pick import pick_filters
from foammesh.rendering import click_turn
from foammesh.support import temp_folders
from foammesh.view.gmsh_workflow.prepare_first import when_prepared
from foammesh.view.label_note import LabelNote
from foammesh.view.widgets.table_filling import filling
from foammesh.view.widgets.answer_label import AnswerLabel


#: DP-9269. Volumes where the model has any, else surfaces.
SOLIDS = 'Solids'


class _Bridge(QObject):
    done = Signal(object, object)          # callback token, result
    failed = Signal(str)


class GmshEntityPanel(QWidget):
    """Filter, Pick, chips, the physical-group table, Coherence, labels."""

    groupsChanged = Signal()
    #: Plan 41 GN3. Emitted with the accepted ``((dim, tag), ...)`` pick.
    pickAccepted = Signal(object)
    #: DP-7976. A pick asked for cannot be made; the words say why.
    pickRefused = Signal(str)
    #: DP-8699. The model was read and is drawn: it can be painted now.
    modelDrawn = Signal()
    #: DP-9114. The model was taken down; it could not be read, and why.
    modelForgotten = Signal()
    modelRefused = Signal(str)

    def __init__(self, controller_provider, view_provider=None, parent=None,
                 store_provider=None, geometry_provider=None, watch=None,
                 client=None):
        """*geometry_provider* answers the geometry as it is now
        (``session_generate.geometry_of``); *watch*, a ``CaseWatch``, tells
        when it may have changed."""
        super().__init__(parent)
        #: DP-8343. What prepares an import that waits, and that it does.
        self._client, self._preparing = client, False
        self._storeProvider = store_provider
        self._geometryProvider = geometry_provider
        #: DP-7976. What the model shown, and the one being read, is made of.
        self._drawnFrom = self._readFrom = None
        #: DP-8010. The geometry a saved selection was shown with.
        self._pendingFrom = None
        self._watch = watch
        if watch is not None:
            watch.geometryChanged.connect(self.dropOutdated)
            watch.meshChanged.connect(self.dropOutdated)    # a restored case
        self._provider = controller_provider
        self._view_provider = view_provider
        self._meshHost = view_provider
        self._controller = None
        self._picker = None
        self._view = None
        #: DP-8765. What was said last, before the note on the labels.
        self._said, self._labelNote = '', LabelNote(self, self._sayLabels)
        self._worker = None
        #: Where the read of the entities under way writes the geometry.
        self._modelFolder = None
        self._groups: list = []
        #: Plan 42 SG13. Physical-group tag -> the patch_uuid it was seeded
        #: from (shared surface names); groups not listed are Gmsh's own.
        self._origins: dict = {}
        self._request = None
        self._queued = None
        #: GM7. A panel with ``set_tags`` waiting for the next pick.
        self._tagTarget = None
        self.pickAccepted.connect(self._deliverTags)
        self._service = None
        self._shared_signature = None
        self._bridge = _Bridge(self)
        self._bridge.done.connect(self._onDone)
        self._bridge.failed.connect(self._onFailed)
        self.setObjectName('gmshEntityPanel')
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)

        self._show = QPushButton(self.tr('Show model for picking'), self)
        self._show.setObjectName('gmshEntityShow')
        self._show.setAccessibleDescription(self.tr(
            'Open the geometry in the Gmsh session and draw its points, '
            'curves, surfaces and volumes in the viewport.'))
        self._show.clicked.connect(self.pressShow)
        layout.addWidget(self._show)

        row = QHBoxLayout()
        self._filters = QButtonGroup(self)
        self._filters.setExclusive(True)
        self._filterButtons: dict = {}
        offered = pick_filters('gmsh', mesh_on_screen=True)
        for name in tuple(entities.FILTERS) + (entities.CELLS,):
            if name not in offered:
                continue
            button = QPushButton(self.tr(name), self)
            button.setCheckable(True)
            button.setObjectName('gmshEntityFilter' + name)
            button.setAccessibleName(self.tr('Select %s') % name.lower())
            self._filters.addButton(button)
            self._filterButtons[name] = button
            row.addWidget(button)
            button.clicked.connect(
                lambda _checked=False, n=name: self.setFilter(n))
        self._filterButtons['Surfaces'].setChecked(True)
        layout.addLayout(row)

        pick = QHBoxLayout()
        self._pick = QPushButton(self.tr('Pick'), self)
        self._pick.setObjectName('gmshEntityPick')
        self._pick.setToolTip(self.tr(
            'Click an entity in the viewport; shift-click adds more'))
        self._pick.clicked.connect(self.beginPick)
        self._accept = QPushButton(self.tr('Accept'), self)
        self._accept.setObjectName('gmshEntityAccept')
        self._accept.setToolTip(self.tr('Enter or e'))
        self._accept.clicked.connect(self.acceptPick)
        self._abort = QPushButton(self.tr('Cancel'), self)
        self._abort.setObjectName('gmshEntityAbort')
        self._abort.setToolTip(self.tr('Escape or q'))
        self._abort.clicked.connect(self.abortPick)
        for button in (self._pick, self._accept, self._abort):
            pick.addWidget(button)
        layout.addLayout(pick)

        self._chips = QListWidget(self)
        self._chips.setObjectName('gmshEntityChips')
        self._chips.setAccessibleName(self.tr('Picked entities'))
        self._chips.setMaximumHeight(72)
        self._chips.setToolTip(self.tr('Double-click a chip to drop it'))
        self._chips.itemDoubleClicked.connect(self._dropChip)
        layout.addWidget(self._chips)

        self._name = QLineEdit(self)
        self._name.setObjectName('gmshEntityGroupName')
        self._name.setPlaceholderText(self.tr('Physical group name'))
        self._name.setAccessibleName(self.tr('Physical group name'))
        layout.addWidget(self._name)
        buttons = QHBoxLayout()
        self._add = QPushButton(self.tr('Add group'), self)
        self._add.setObjectName('gmshEntityAddGroup')
        self._members = QPushButton(self.tr('Set members'), self)
        self._members.setObjectName('gmshEntitySetMembers')
        self._rename = QPushButton(self.tr('Rename'), self)
        self._rename.setObjectName('gmshEntityRename')
        self._remove = QPushButton(self.tr('Remove'), self)
        self._remove.setObjectName('gmshEntityRemove')
        for button, handler in ((self._add, self.addGroup),
                                (self._members, self.setMembers),
                                (self._rename, self.renameGroup),
                                (self._remove, self.removeGroup)):
            button.clicked.connect(handler)
            buttons.addWidget(button)
        layout.addLayout(buttons)

        self._table = QTableWidget(0, 5, self)
        self._table.setObjectName('gmshEntityGroups')
        self._table.setAccessibleName(self.tr('Physical groups'))
        self._table.setHorizontalHeaderLabels(
            [self.tr('Kind'), self.tr('Tag'), self.tr('Name'),
             self.tr('Entities'), self.tr('Origin')])
        # DP-7185 (manual lane G1): every column but Entities kept Qt's
        # default 100 px, so in the dock Entities showed two letters and
        # Origin was off to the right. The short columns take their
        # contents' width and Entities the rest; a cut Entities cell shows
        # all its members in the tooltip.
        header = self._table.horizontalHeader()
        header.setMinimumSectionSize(24)
        for column in (0, 1, 2, 4):
            header.setSectionResizeMode(column, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(3, QHeaderView.Stretch)
        self._table.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._table.setTextElideMode(Qt.TextElideMode.ElideRight)
        self._table.verticalHeader().setVisible(False)
        self._table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self._table.setSelectionMode(QAbstractItemView.SingleSelection)
        self._table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self._table.setTabKeyNavigation(False)
        # Plan 54 W2. A surface of the model is named in one place, the
        # surface table on Geometry: Rename is off on such a row.
        self._table.itemSelectionChanged.connect(self._syncRename)
        layout.addWidget(self._table)

        tools = QHBoxLayout()
        self._coherence = QPushButton(self.tr('Coherence'), self)
        self._coherence.setObjectName('gmshEntityCoherence')
        self._coherence.setToolTip(self.tr(
            'Remove duplicate entities, as Geometry\u00a0→\u00a0Coherence '
            'does in Gmsh'))
        self._coherence.clicked.connect(self.runCoherence)
        self._labels = QCheckBox(self.tr('Entity labels'), self)
        self._labels.setObjectName('gmshEntityLabels')
        self._labels.toggled.connect(self.setLabels)
        self._labels.clicked.connect(
            lambda on: self._intoView() if on else None)
        tools.addWidget(self._coherence)
        tools.addWidget(self._labels)
        layout.addLayout(tools)
        # Plan 41 GN23 (FM-04): named selections of entities.
        keep = QHBoxLayout()
        self._selName = QLineEdit(self)
        self._selName.setObjectName('gmshEntitySelectionName')
        self._selName.setPlaceholderText(self.tr('Selection name'))
        self._selName.setAccessibleName(self.tr('Entity selection name'))
        self._selSave = QPushButton(self.tr('Save selection'), self)
        self._selSave.setObjectName('gmshEntitySelectionSave')
        self._selSave.setToolTip(self.tr(
            'Keep the picked entities under this name with the case'))
        self._selSave.clicked.connect(self.saveSelection)
        keep.addWidget(self._selName)
        keep.addWidget(self._selSave)
        layout.addLayout(keep)
        recall = QHBoxLayout()
        self._selCombo = QComboBox(self)
        self._selCombo.setObjectName('gmshEntitySelectionCombo')
        self._selCombo.setAccessibleName(self.tr('Saved entity selections'))
        self._selShow = QPushButton(self.tr('Show selection'), self)
        self._selShow.setObjectName('gmshEntitySelectionShow')
        self._selShow.clicked.connect(self.showSelection)
        self._selDelete = QPushButton(self.tr('Delete selection'), self)
        self._selDelete.setObjectName('gmshEntitySelectionDelete')
        self._selDelete.clicked.connect(self.deleteSelection)
        for widget in (self._selCombo, self._selShow, self._selDelete):
            recall.addWidget(widget)
        layout.addLayout(recall)
        self._status = AnswerLabel(self)
        self._status.setObjectName('gmshEntityStatus')
        layout.addWidget(self._status)
        self._syncButtons()
        self.refreshSelections()
        # Plan 48 PK (DP-4503): Cells is offered while a mesh is on screen.
        _on_screen.subscribe(self._syncButtons)
        # Plan 48 PA2: the local API reaches this panel through the case
        # session (the window registers nothing else for it).
        self._api = EntityPanelApi(self)
        self.registerApi()

    # -- state -------------------------------------------------------------- #

    def picker(self):
        return self._picker

    _refused: bool = False
    _failed: str = ''
    _coherenceRemoved: dict = {}

    def idle(self) -> bool:
        """True when no worker is running and none has a result to deliver."""
        return self._worker is None and not self._preparing

    def busy(self) -> bool:
        # DP-8588. Until the answer is delivered, not until the thread ends:
        # a read begun in between lost its folder to the answer before it.
        return not self.idle()

    def status(self) -> str:
        return self._status.text()

    def groups(self) -> list:
        return list(self._groups)

    def _syncButtons(self) -> None:
        ready = self._picker is not None
        active = ready and self._picker.active
        for button in (self._pick,):
            button.setEnabled(ready and not active)
        self._accept.setEnabled(active)
        self._abort.setEnabled(active)
        for button in (self._add, self._members, self._rename, self._remove,
                       self._coherence):
            button.setEnabled(ready)
        self._syncRename()
        self._labels.setEnabled(ready)
        for name, button in self._filterButtons.items():
            button.setEnabled(ready)
            if name == entities.CELLS:
                button.setVisible(self.meshOnScreen())
        cells = self._filterButtons.get(entities.CELLS)
        if (cells is not None and cells.isChecked()
                and not self.meshOnScreen()):
            # the mesh went away under a Cells pick: back to surfaces
            if active:
                self._picker.abort()
            self.setFilter('Surfaces')

    def setMeshViewport(self, provider) -> None:
        """Where this panel looks for the mesh on screen: a callable that
        returns the viewport (default: the one the model is drawn in)."""
        self._meshHost = provider
        self._syncButtons()

    def meshView(self):
        """The mesh drawing in this panel's viewport, or None."""
        provider = self._meshHost
        host = provider() if callable(provider) else None
        return None if host is None else _on_screen.current(host)

    def meshOnScreen(self) -> bool:
        return self.meshView() is not None

    def offeredFilters(self) -> list:
        """The filter buttons on offer: Cells only while a mesh is on screen
        (Plan 48 PK)."""
        shown = self.meshOnScreen()
        return [name for name in self._filterButtons
                if name != entities.CELLS or shown]

    def _syncMeshPicker(self) -> None:
        """Cells are hit on the mesh the viewport draws: hand the picker to
        that drawing while Cells is the filter of a live pick."""
        view = self.meshView()
        if view is None or self._picker is None:
            return
        if self._picker.active and self._picker.filter == entities.CELLS:
            view.attach_picker(self._picker)
        else:
            view.detach_picker()

    def _sayLabels(self, _text: str) -> None:
        self._say(self._said)

    def _say(self, text: str) -> None:
        self._said = text
        text = display_unit.in_text(' '.join(
            part for part in (text, self._labelNote.text) if part))
        self._status.setText(text)

    def forgetCase(self) -> None:
        """DP-7933. The picks are entities of the case that closed: a group
        made next would have taken their numbers in another model."""
        if self._request is not None or (
                self._picker is not None and self._picker.active):
            self.abortPick()
        self._forgetModel()
        self._pending = ()
        self._tagTarget = None
        self._chips.clear()
        # DP-8794. The groups and the saved selections of the closed case
        # stayed until the model of the next one was read.
        self._ofBefore = self._worker is not None
        self._reseedAgain = self._showAgain = False
        self._origins, self._coherenceRemoved = {}, {}
        self._shared_signature, self._note = None, ''
        self.setGroups([])
        self._selCombo.clear()
        self._name.clear()                     # DP-8150
        self._selName.clear()
        self._say('')

    def _refuse(self, text: str) -> None:
        """Say why a button did nothing; the local API reads the flag."""
        self._refused = True
        self._say(text)

    # -- the model ---------------------------------------------------------- #

    def _geometryNow(self):
        provider = self._geometryProvider
        try:
            return provider() if callable(provider) else None
        except Exception:                            # noqa: BLE001
            return None                              # no case to compare with

    def _changedSince(self, drawn) -> bool:
        now = self._geometryNow() if drawn is not None else None
        return now is not None and now.key != drawn.key

    def _forgetModel(self) -> None:
        """Take the model down: nothing can be picked until it is read."""
        self._picker = self._drawnFrom = self._pendingFrom = None
        if self._watch is not None:
            self._watch.stop()
        view, self._view = self._view, None
        if view is not None:
            view.dispose()
        self.modelForgotten.emit()

    def readAgain(self) -> bool:
        """DP-9114. Read the model again for a page that lists part of it;
        not (False) where the import would be prepared first for that."""
        if self._picker is not None or self._importWaits():
            return False
        self.showModel()
        return True

    def pickBodies(self, wanted: bool) -> None:
        """DP-8364. A build step picks the bodies, every other pick what the
        outer domain left of them: the model shown is read again when it is
        the other one."""
        try:
            asked = getattr(self._currentController(), 'bodies_to_pick', None)
            if asked is not None and asked(wanted) \
                    and self._picker is not None and not self.busy():
                self._forgetModel()
        except Exception:                            # noqa: BLE001
            return                          # said when the model is read

    def modelGone(self) -> None:
        """DP-8105. The case has no model any more: the last command of Build
        solid was removed, and there is nothing to read in its place."""
        self._showAgain = False
        self._goneWhileRead = self._modelFolder is not None
        if self._picker is not None and self._picker.active:
            self.abortPick()
        self._forgetModel()
        self._pending = ()
        self._chips.clear()
        self.setGroups([])
        self._syncButtons()
        self._say('')
        self._tellWindow()

    def modelChanged(self, solids: int = 0) -> None:
        """DP-8682. The model shown was built on, or a command was taken off
        it, by anyone: it is drawn as it is now. What the Build panel does by
        its own buttons it draws itself, when it has ended.

        DP-8587. *solids*: how many commands of Build solid were added, or
        (negative) taken off. With nothing shown, after a clear, the model
        is drawn for either, as the Build panel does; what was built is
        also brought into view where a mesh has the picture."""
        panel = self._askingPanel()
        if panel is not None:
            if panel.busy():
                return
            panel.syncSteps()
        if self.showsBuildAlone() and not self.busy():
            self._forgetModel()
            self.showBuild()
            if solids > 0:
                self._intoView()                                  # DP-8589
            return
        if self._picker is None and self._modelFolder is None:
            if not solids:
                return
            if self._importWaits():         # it is drawn without the import
                self.showBuild()
                if self._modelFolder is None:
                    self._readModel(self._controller)     # DP-8589
                if solids > 0:
                    self._intoView()
                return
        self._endOldPick()
        self.pressShow() if solids > 0 else self.showModel()

    def _endOldPick(self) -> None:
        if self._picker is not None and self._picker.active:
            reason = self.tr('The pick ended: the model was changed. Pick '
                             'again in the model as it is now.')
            self._endDirect(reason) if self._direct else self.endPick(reason)

    def followModel(self) -> None:
        """DP-8589. After a script, a model command, or a file opened or
        merged, also one that failed half way: what is shown is the model as
        it is now, and nothing when it is empty, as after Clear. A model it
        made is seen where a mesh has the picture; one put away stays away
        when no shape was changed."""
        try:
            left = self._currentController().take_model_left()
        except Exception:                            # noqa: BLE001
            return                                   # no case, or no model
        self._tellWindow()
        if left == 'empty':
            self.modelGone()
        elif left == 'shaped' or left and not (
                self._picker is None and self._modelFolder is None):
            self._endOldPick()
            if self._importWaits() and not self.busy():
                # to prepare it would put it in the place of this model
                self._readModel(self._controller)
            else:
                self.showModel()
            if left == 'shaped':
                self._intoView()

    @staticmethod
    def _tellWindow() -> None:
        """DP-8781. The Geometry page says what is on the model too."""
        from foammesh.app import app

        tell = getattr(getattr(app, 'window', None), 'gmshModelFollowed',
                       None)
        if callable(tell):
            tell()

    def _importWaits(self) -> bool:
        """Whether reading the model would prepare the import first."""
        try:
            asked = getattr(self._currentController(), 'import_waits', None)
            return asked is not None and asked() is True
        except Exception:                            # noqa: BLE001
            return False                    # said when the model is read

    #: The model went while it was read: what is read is not drawn.
    _goneWhileRead = False

    def _isOutdated(self) -> bool:
        """Whether the geometry changed since the model shown was read. The
        cells of a mesh are picked in the mesh, so such a pick goes on."""
        if self._picker is None:
            return bool(self._pending) and self._changedSince(
                self._pendingFrom)
        return (not (self._picker.active
                     and self._picker.filter == entities.CELLS)
                and self._changedSince(self._drawnFrom))

    def _pickedFrom(self):
        """The geometry the entities a button acts on are numbered in."""
        return (self._drawnFrom if self._picker is not None
                else self._pendingFrom)

    def dropOutdated(self, _accepted: bool = False) -> bool:
        """DP-7976. Take down a model the geometry has changed under.

        Its numbers are of the bodies there were: a body added since cannot
        be picked in it, and a tag picked in it may be another entity now.
        True when it was taken down; a pick under way ends with the reason.
        """
        if not self._isOutdated():
            return False
        reason = self.tr('The geometry changed after it was drawn for '
                         'picking. Show the model again and pick in that.')
        picker = self._picker
        active = picker is not None and picker.active
        if active or _accepted or self._request is not None:
            self._endReason = reason
            if active:
                picker.abort()                       # -> _afterAbort
            else:
                self._afterAbort()
            self._endReason = ''
            self.pickRefused.emit(reason)
        self._forgetModel()
        self._pending = ()
        self._chips.clear()
        self._syncButtons()
        self._say(reason)
        self.showBuild()
        return True

    # -- DP-8595: what Build solid made, beside an import that waits -------- #

    def showBuild(self) -> None:
        """Draw what Build solid made while the import beside it waits.

        The import is in the case and in the view from the moment it is read;
        the model that holds both is there once the geometry is prepared. Until
        then the built solids would have left the picture. They are drawn to
        be seen: a pick still reads the whole model (:meth:`showModel`)."""
        if self._view_provider is None or self._view is not None \
                or self.busy():
            return
        try:
            controller = self._currentController()
            asked = getattr(controller, 'shows_build_alone', None)
            if asked is None or asked() is not True:
                return
        except Exception:                            # noqa: BLE001
            return                                   # no case, or none to show
        self._buildOf = controller
        self._modelFolder = directory = temp_folders.make('entities')
        self._start('build', lambda: controller.build_alone(directory))

    _buildOf = None

    def _buildStillAlone(self) -> bool:
        """No other case was opened, and nothing prepared, meanwhile."""
        held, self._buildOf = self._buildOf, None
        try:
            return self._currentController() is held \
                and held.shows_build_alone()
        except Exception:                            # noqa: BLE001
            return False

    def showsBuildAlone(self) -> bool:
        return self._view is not None and self._view.alone

    def _drawBuild(self, rows, vtp_path) -> None:
        from foammesh.rendering.gmsh_entity_view import GmshEntityView

        host = self._view_provider()
        if host is None or not vtp_path:
            return
        bounds = getattr(host, 'getBounds', None)
        before = bounds() if callable(bounds) else None
        self._view = GmshEntityView(host, entities.EntityPicker(
            entities.EntityMap.from_vtp(vtp_path, rows)))
        self._view.alone = True
        self._labelNote.follow(self._view)
        self._view.show(vtp_path)
        frame = getattr(host, 'frameNewModel', None)
        if callable(frame):
            frame(before)

    #: Why the pick under way ends, when the person did not end it.
    _endReason = ''

    def _endWaiting(self, reason: str) -> None:
        """The model could not be shown: a pick that waited for it ends."""
        waiting = self._queuedPick is not False or self._queued is not None
        self._queuedPick = self._direct = False
        if waiting:
            self._endReason = reason
            self._endRequest()
            self._endReason = ''
            self.pickRefused.emit(reason)
        self.modelRefused.emit(reason)

    def pickedOn(self, row: dict) -> dict | None:
        """DP-7976. The mark of *row*, picked in the model shown here: a row
        stored after the geometry changed still says what it was picked on.
        A number typed with no model shown is of the case as it is now
        (DP-8026)."""
        shown = self._picker is not None or self._pending
        drawn = (self._pickedFrom() if shown else None) or self._geometryNow()
        return drawn.mark(row) if drawn is not None else None

    def _currentController(self):
        """DP-5721. The open case's session controller, asked each time:
        one kept from the first case listed that case's groups after another
        was opened (the walk renamed a group the table did not hold)."""
        controller = self._provider()
        if controller is not self._controller:
            known = self._controller is not None
            self._controller = controller
            if known:
                self._picker = None
                self._origins = {}
                self._coherenceRemoved = {}
                self.setGroups([])                           # DP-8794
                self.modelForgotten.emit()
        return controller

    def pressShow(self) -> None:
        """The Show button: the model is read, and is in the picture."""
        self.showModel()
        self._intoView()

    def _intoView(self) -> None:
        """DP-8511. A mesh has the picture: what was asked for by hand is seen
        in the Geometry view, as an imported body is."""
        host = self._view_provider() if self._view_provider else None
        if getattr(host, 'gmshModelAside', False) is True:
            from foammesh.app import app
            from foammesh.view.display_control import view_modes

            app.window.applyViewMode(view_modes.GEOMETRY)

    def showModel(self) -> None:
        if self.busy():
            # DP-5720. A build that lands while the last one is still being
            # read must not leave the table on the older model.
            self._showAgain = True
            return
        self._showAgain = False
        try:
            controller = self._currentController()
        except Exception as error:                   # noqa: BLE001
            self._refuse(str(error))
            self._endWaiting(str(error))
            return
        self._preparing = True
        if not when_prepared(controller, self._client, say=self._say,
                             then=lambda: self._prepared(controller),
                             refused=lambda *told: self._prepared(
                                 controller, *told)):
            self._preparing = False
            self._readModel(controller)

    def _prepared(self, controller, reason: str = '',
                  cancelled: bool = False) -> None:
        """DP-8343. The import is ready to be read, or *reason* says why it
        is not."""
        self._preparing = False
        if controller is not self._controller:
            return                                   # another case is open
        if reason and not cancelled and controller.builder().steps:
            self._note, reason = reason, ''          # what was built is shown
        if reason:
            self._showAgain = False
            self._refuse(reason)
            self._endWaiting(reason)
            return
        self._showAgain = False
        self._readModel(controller)

    def _readModel(self, controller) -> None:
        # DP-7664: kept until the table has read it (`_forgetModelFolder`).
        self._modelFolder = directory = temp_folders.make('entities')
        self._say(self.tr('Opening the geometry…'))
        self._readFrom = self._geometryNow()
        self._start('model', lambda: controller.entity_model(directory))

    def setModel(self, rows, vtp_path) -> None:
        """Install the entity table and draw the model (also used by tests)."""
        entity_map = (entities.EntityMap.from_vtp(vtp_path, rows)
                      if vtp_path else
                      entities.EntityMap.from_session(rows))
        self._picker = entities.EntityPicker(entity_map)
        self._picker.set_filter(self.filterName())
        self._picker.subscribe(self._onPickerChange)
        self._drawnFrom, self._readFrom = self._readFrom, None
        if self._watch is not None:
            self._watch.stop()                       # of the case before
            self._watch.start()
        if self._view_provider is not None:
            from foammesh.rendering.gmsh_entity_view import GmshEntityView

            host = self._view_provider()
            # DP-8105. What was on screen, the model drawn before included.
            bounds = getattr(host, 'getBounds', None)
            before = bounds() if callable(bounds) else None
            if self._view is not None:
                # Also with nothing left to draw: the last solid was removed.
                self._view.dispose()
                self._view = None
            if host is not None and vtp_path:
                self._view = GmshEntityView(host, self._picker)
                self._labelNote.follow(self._view)
                if self._drawing is not None:
                    self._view.setSettings(*self._drawing)
                self._view.show(vtp_path)
                if self._labels.isChecked():
                    # DP-8539. A model shown again came without them.
                    self._view.setLabels(True)
                frame = getattr(host, 'frameNewModel', None)
                if callable(frame):
                    frame(before)
        self._syncButtons()
        self._refreshChips()
        self.modelDrawn.emit()
        if self._queued is not None:
            self._queued = None
            self.beginPick()
        elif self._queuedPick is not False:
            filter_name, self._queuedPick = self._queuedPick, False
            self._startFor(filter_name)

    _drawing = None
    #: DP-6161. A pick asked for before the model was shown waits for it
    #: (``False``: none waiting; else the filter name or ``None``).
    _queuedPick = False

    def setDrawing(self, settings, planes=None) -> None:
        """Plan 48 GM11a (DP-4457). Draw the geometry by the Gmsh
        ``Geometry.*`` values (``None``: the plain look); a view made later
        starts from the same values."""
        self._drawing = None if settings is None else (settings, planes)
        if self._view is not None:
            self._view.setSettings(settings, planes)

    # -- picking ------------------------------------------------------------ #

    def filterName(self) -> str:
        for name, button in self._filterButtons.items():
            if button.isChecked():
                return name
        return 'Surfaces'

    def setFilter(self, name: str) -> None:
        self._filterButtons[name].setChecked(True)
        if self._picker is not None:
            self._picker.set_filter(name)
            self._syncMeshPicker()

    def beginPick(self) -> None:
        if self._picker is None:
            return
        if self.filterName() != entities.CELLS and self._isOutdated():
            self._forgetModel()                  # read again, then picked in
            self._queuedPick = self.filterName()
            self._takeClicks()
            self.showModel()
            return
        self._takeClicks()
        self._picker.begin(self.filterName(), on_accept=self._afterAccept,
                           on_abort=self._afterAbort)
        self._syncMeshPicker()
        self._sayPick()
        self._syncButtons()

    def _sayPick(self) -> None:
        """What the open pick holds, or what to click (DP-8837: the line
        still said that nothing was picked after three picks)."""
        count = len(self._picker.selection)
        if count:
            self._say(self.tr('%d picked. Shift-click adds more; Enter '
                              'accepts, Escape cancels.') % count)
            return
        self._say(self.tr('Click %s in the viewport; shift-click adds more; '
                          'Enter accepts, Escape cancels.')
                  % self.filterName().lower())

    def _takeClicks(self) -> None:
        """DP-8732. The clicks in the view are this pick's from now on, a
        pick that waits for its model included."""
        provider = (self._meshHost if self.filterName() == entities.CELLS
                    else None) or self._view_provider
        click_turn.take(provider() if provider is not None else None,
                        self._loseClicks, self._cancelOpenPick)

    def pickIsOpen(self) -> bool:
        """A pick is open, or waits for its model (DP-8837)."""
        return self._pickIsOpen()

    def _pickIsOpen(self) -> bool:
        return (self._picker is not None and self._picker.active
                or self._queued is not None or self._queuedPick is not False)

    def _cancelOpenPick(self) -> None:
        """DP-8757. A pick left open kept the model over the mesh made then,
        until Cancel was pressed."""
        if self._pickIsOpen():
            self._queuedPick = False
            self.abortPick()

    def _loseClicks(self) -> None:
        """Another tool of the view was started: the pick ends, and who asked
        for it is told."""
        if not self._pickIsOpen():
            return
        reason = self.tr('The pick ended: another tool was started.')
        self._queuedPick = False
        if self._direct:
            self._endDirect(reason)
        else:
            self.endPick(reason)

    def hasModel(self) -> bool:
        return self._picker is not None

    def isDrawn(self) -> bool:
        """Whether the model is in the scene, or is being read for it."""
        return self._view is not None or self._modelFolder is not None

    # -- the one Pick tool (Plan 42 SG13) ------------------------------------ #

    def registerAsPicker(self, service=None) -> None:
        """Become the picker that serves the application's PickRequests."""
        if service is None:
            from .shared_pick import selection_service
            service = selection_service()
        self._service = service
        service.set_pick_driver(self.serveRequest, source=self)
        service.state_changed.connect(self._onServiceState)

    def serveRequest(self, request) -> bool:
        """Start a page's :class:`PickRequest`; load the model if needed."""
        name = next((n for n in request.filters
                     if n in self.offeredFilters()), None)
        if name is None:
            self._service.refuse(self.tr('Nothing here can be picked as %s.')
                                 % ', '.join(request.filters))
            return False
        self._endDirect(self.tr('The pick ended: another one was started.'))
        self._request = request
        self.setFilter(name)
        if name != entities.CELLS:
            self.pickBodies(False)
        if name != entities.CELLS and self._isOutdated():
            self._forgetModel()                  # read again, then picked in
        if self._picker is None:
            self._queued = request
            self._takeClicks()
            self.showModel()
            return self._request is not None
        self._queued = None
        self.beginPick()
        return True

    def _endRequest(self, accepted=None) -> None:
        request, self._request, self._queued = self._request, None, None
        service = self._service
        if request is None or service is None:
            return
        if service.active_pick is request:
            if accepted is None:
                if self._endReason:
                    service.refuse(self._endReason)
                service.cancel_pick()
            else:
                service.accept_pick(accepted)

    def pickFor(self, filter_name: str | None = None) -> bool:
        """Start a pick on behalf of another panel (GN3's entity fields).

        Returns False, with the reason in the status line, when the model is
        not shown yet.  The result arrives as :attr:`pickAccepted`.
        """
        if self._request is not None:
            # DP-8461. The answer is for this panel only.
            self.endPick(self.tr('The pick ended: another one was started.'))
        self._tagTarget = None
        self._direct = self._startFor(filter_name)
        panel = self._askingPanel()
        self._askerSeen = panel is not None and panel.isVisible()
        return self._direct

    #: DP-8461. A pick started by ``pickFor`` is open, and whether the panel
    #: that asked (``asker``, a weak reference) was on screen then.
    _direct = False
    _askerSeen = False
    asker = None

    def _askingPanel(self):
        panel = self.asker() if self.asker is not None else None
        return panel if panel is not None and shiboken6.isValid(panel) else None

    def endPick(self, reason: str) -> None:
        """End the open pick for *reason*; who asked for it is told."""
        self._endReason = reason
        try:
            self.abortPick()
        finally:
            self._endReason = ''
        self._say(reason)

    def _endDirect(self, reason: str) -> None:
        """DP-8461. End a pick another panel started with ``pickFor``."""
        if self._direct:
            self._queuedPick = False
            self.endPick(reason)
            self.pickRefused.emit(reason)

    def endPickOffItsPage(self) -> None:
        """DP-8461. The page of the panel that asked was left."""
        panel = self._askingPanel()
        if self._direct and self._askerSeen and (
                panel is None or not panel.isVisible()):
            self._endDirect(self.tr('The pick ended: its page was left.'))

    def _startFor(self, filter_name) -> bool:
        if filter_name != entities.CELLS and self._isOutdated():
            self._forgetModel()                  # read again, then picked in
        if self._picker is None:
            # DP-6161. Asking for a pick shows the model; the pick starts
            # when it has loaded.
            self._queuedPick = filter_name
            self._takeClicks()
            self.showModel()
            return self._queuedPick is not False
        if filter_name == SOLIDS:
            # DP-9269. A Boolean picks solids; a model without one has faces.
            filter_name = ('Volumes' if self._picker.map.entities(3)
                           else 'Surfaces')
        if filter_name in self._filterButtons:
            self.setFilter(filter_name)
        self.beginPick()
        return True

    def pickInto(self, target, filter_name: str | None = None,
                 row_index: int | None = None) -> bool:
        """Start a pick whose entities fill ``target.set_tags`` (GM7).

        *target* is a panel with ``set_tags(tags, row_index)``: the entity
        controls (embed, compound, recombine, reverse) and the structure
        controls. The tags of the accepted entities go into the row, so they
        are picked, not typed. ``False``, with the reason in the status line,
        when the model is not shown yet.
        """
        if not self.pickFor(filter_name):
            return False
        self._tagTarget = (target, row_index)
        return True

    def _deliverTags(self, chosen) -> None:
        pending, self._tagTarget = self._tagTarget, None
        if pending is None:
            return
        target, row_index = pending
        target.set_tags([int(entity[1]) for entity in chosen], row_index)

    def acceptPick(self) -> None:
        if self._picker is None:
            return
        try:
            self._picker.accept()          # -> _afterAccept
        except entities.PickRefusal as error:
            self._refuse(str(error))

    def _afterAccept(self, chosen) -> None:
        """The pick ended with *chosen*, by the Accept button or by Enter in
        the viewport (it used to reach only the button)."""
        if (any(entity[0] != entities.ELEMENT_DIM for entity in chosen)
                and self.dropOutdated(True)):
            return
        self._pending = chosen
        # DP-7176 (manual lane G1): the picker tells "accept" before this
        # runs, so the chips were drawn from the previous accepted pick.
        self._refreshChips()
        self._syncMeshPicker()
        self._say(self.tr('%d picked.') % len(chosen))
        self._syncButtons()
        self._direct = False
        self.pickAccepted.emit(tuple(chosen))
        self._endRequest(tuple(chosen))

    def abortPick(self) -> None:
        was_live = self._picker is not None and self._picker.active
        if self._picker is not None:
            self._picker.abort()           # -> _afterAbort
        if not was_live:
            self._afterAbort()

    def _afterAbort(self) -> None:
        self._pending = ()
        self._tagTarget = None
        direct, self._direct = self._direct, False
        self._syncMeshPicker()
        self._say(self.tr('Pick cancelled.'))
        self._syncButtons()
        self._endRequest()
        if direct and not self._endReason:
            # DP-8461. Else the next pick would answer the panel that asked.
            self.pickRefused.emit(self.tr('Pick cancelled.'))

    _pending: tuple = ()
    _reseedAgain: bool = False
    _showAgain: bool = False
    _note: str = ''

    def pickedEntities(self) -> tuple:
        """What a button acts on: the live chips, else the accepted pick."""
        if self._picker is not None and self._picker.active:
            return self._picker.selection
        return tuple(self._pending)

    def _onPickerChange(self, what: str) -> None:
        if what in ('selection', 'begin', 'accept', 'abort', 'filter'):
            self._refreshChips()
        if (what in ('selection', 'filter') and self._picker is not None
                and self._picker.active):
            self._sayPick()                                  # DP-8837
        self._syncButtons()

    def _refreshChips(self) -> None:
        self._chips.clear()
        if self._picker is None:
            return
        shown = (self._picker.selection if self._picker.active
                 else tuple(self._pending))
        for entity in shown:
            self._chips.addItem(entities.chip_text(
                entity, self._picker.map.name_of(entity)))

    def _dropChip(self, item) -> None:
        row = self._chips.row(item)
        shown = self.pickedEntities()
        if self._picker is not None and 0 <= row < len(shown):
            if self._picker.active:
                self._picker.remove_chip(shown[row])
            else:
                self._pending = tuple(e for e in shown if e != shown[row])
                self._refreshChips()

    # -- physical groups ---------------------------------------------------- #

    def _selectedGroup(self):
        row = self._table.currentRow()
        if 0 <= row < len(self._groups):
            return self._groups[row]
        return None

    def addGroup(self) -> None:
        if self.dropOutdated():
            self._refuse(self.status())
            return
        picked, name = self.pickedEntities(), self._name.text()
        self._edit(lambda editor: editor.add(name, picked))

    def isShared(self, group) -> bool:
        """True for a surface group seeded from the shared surface names."""
        return (group is not None and group.dim == 2
                and group.tag in self._origins)

    #: Plan 54 W2. Where a surface of the model is named.
    SHARED_NAME_NOTE = ('This group is a surface of the model. It is named, '
                        'split, merged and removed in the surface table on '
                        'Geometry; its name is shown here read-only.')

    def _refuseShared(self) -> None:
        self._refuse(self.tr(self.SHARED_NAME_NOTE))

    def _syncRename(self) -> None:
        """Rename is for the groups made here, not for the model's surfaces."""
        shared = self.isShared(self._selectedGroup())
        self._rename.setEnabled(self._picker is not None and not shared)
        self._rename.setToolTip(self.tr(self.SHARED_NAME_NOTE)
                                if shared else '')

    def setMembers(self) -> None:
        if self.dropOutdated():
            self._refuse(self.status())
            return
        group, picked = self._selectedGroup(), self.pickedEntities()
        if group is None:
            self._refuse(self.tr('Select a group in the table first.'))
            return
        if self.isShared(group):
            self._refuseShared()
            return
        self._edit(lambda editor: editor.set_members(group.dim, group.tag,
                                                     picked))

    def renameGroup(self) -> None:
        group, name = self._selectedGroup(), self._name.text()
        if group is None:
            self._refuse(self.tr('Select a group in the table first.'))
            return
        if self.isShared(group):
            # Plan 54 W2. One place names a surface: Geometry.
            self._refuseShared()
            return
        self._edit(lambda editor: editor.rename(group.dim, group.tag, name))

    def removeGroup(self) -> None:
        group = self._selectedGroup()
        if group is None:
            self._refuse(self.tr('Select a group in the table first.'))
            return
        if self.isShared(group):
            self._refuseShared()
            return
        self._edit(lambda editor: editor.remove(group.dim, group.tag))

    def renameShared(self, patch_uuid: str, name: str) -> None:
        """Rename a shared surface group through the shared naming step.

        The manifest is the one store of the name; this asks the same
        operation the Geometry step's Rename does, and the session group
        follows when the selection service republishes the scopes.
        """
        name = (name or '').strip()
        if not name:
            self._refuse(self.tr('A physical group needs a name.'))
            return
        from foammesh.app import app
        from foammesh.view.facade_client import FailedResult, submit

        def done(result):
            if isinstance(result, FailedResult):
                self._say(result.message)
                return
            self._say(self.tr('Renamed in the shared surface names.'))
            self.reseed()

        submit(app.facadeClient, 'geometry.patches.rename',
               {'patch_uuid': patch_uuid, 'name': name}, then=done)

    def reseed(self) -> None:
        """Seed the shared surface names into the open model and re-read."""
        if self.busy():
            self._reseedAgain = True
            return
        self._shared_signature = self._sharedNames()
        try:
            controller = self._currentController()
        except Exception as error:                   # noqa: BLE001
            self._say(str(error))
            return
        seed = getattr(controller, 'seed_shared_groups', None)
        if seed is None:
            self.loadGroups()
            return
        self._start('seed', seed)

    def _onServiceState(self, *_args) -> None:
        """A shared rename shows in the groups table without a click."""
        if self._service is None or self._picker is None:
            return
        names = self._sharedNames()
        # DP-8629. None: a rename leaves the geometry to be prepared again,
        # and the names come with that.
        if names and names != self._shared_signature:
            self.reseed()

    def _sharedNames(self) -> tuple:
        """The names of the prepared surfaces, which the groups take."""
        if self._service is None:
            return ()
        return tuple(sorted(
            (e.stable_id, e.label, str(dict(e.metadata).get('solver_name')))
            for e in self._service.entities(
                kinds=(SelectionKind.SURFACE_GROUP,), include_invalid=False)
            if e.owner == 'prepared-groups'))

    def _stillReading(self) -> bool:
        """DP-8560. Say that a control has to wait for the read under way:
        it returned without a word, and nothing was done."""
        if self.busy():
            self._refuse(self.tr('Not done: the model is still being read. '
                                 'Try again when this has ended.'))
            return True
        return False

    def _edit(self, change) -> None:
        if self._stillReading():
            return
        try:
            controller = self._currentController()
        except Exception as error:                   # noqa: BLE001
            self._say(str(error))
            return

        def work():
            editor = controller.physical_editor()
            change(editor)
            return editor.groups()

        self._start('groups', work)

    def loadGroups(self) -> None:
        if self.busy():
            self._reseedAgain = True         # DP-8560: read after this one
            return
        controller = self._currentController()
        self._start('groups_load',
                    lambda: controller.physical_editor().groups())

    def setGroups(self, groups) -> None:
        self._groups = list(groups)
        with filling(self._table):
            self._table.setRowCount(len(self._groups))
            for row, group in enumerate(self._groups):
                members = ', '.join(entities.chip_text((group.dim, t))
                                    for t in group.entities)
                origin = (self.tr('Shared') if self.isShared(group)
                          else self.tr('Gmsh'))
                for column, text in enumerate((
                        humanise_option(entities._DIM_NAME[group.dim]),
                        str(group.tag), group.name, members, origin)):
                    item = QTableWidgetItem(text)
                    item.setFlags(item.flags() & ~Qt.ItemIsEditable)
                    if column in (2, 3):
                        item.setToolTip(text)
                    self._table.setItem(row, column, item)
        self.groupsChanged.emit()

    # -- named selections of entities (GN23) -------------------------------- #

    def _store(self):
        getter = self._storeProvider
        try:
            return getter() if callable(getter) else None
        except Exception:                            # noqa: BLE001
            return None

    def selectionNames(self) -> list:
        return [self._selCombo.itemText(i)
                for i in range(self._selCombo.count())]

    def refreshSelections(self, keep: str = '') -> None:
        from foammesh.core.gmsh import named_selections as store_

        store = self._store()
        found = sorted(n for n, r in (store_.load(store).items() if store
                                      else ())
                       if r.get('kind') == store_.ENTITY)
        self._selCombo.clear()
        self._selCombo.addItems(found)
        if keep in found:
            self._selCombo.setCurrentText(keep)

    def saveSelection(self) -> bool:
        from foammesh.core.gmsh import named_selections as store_

        store = self._store()
        if store is None:
            self._say(self.tr('Selections are kept with the case; open a '
                              'project first.'))
            return False
        if self.dropOutdated():
            return False
        name, picked = self._selName.text().strip(), self.pickedEntities()
        drawn = self._pickedFrom()
        try:
            store_.save(store, name, entities=picked, picked_on=(
                drawn.mark_of(picked) if drawn is not None else None))
        except store_.SelectionError as error:
            self._say(self.tr('Not saved: %s.') % error)
            return False
        self.refreshSelections(name)
        self._say(self.tr('Selection "%s" saved.') % name)
        return True

    def showSelection(self) -> bool:
        from foammesh.core.gmsh import named_selections as store_

        store, name = self._store(), self._selCombo.currentText()
        try:
            record = store_.get(store, name) if store else None
        except store_.SelectionError as error:
            self._say(str(error))
            return False
        if record is None or record.get('kind') != store_.ENTITY:
            self._say(self.tr('Choose a saved entity selection first.'))
            return False
        self.dropOutdated()
        now, mark = self._geometryNow(), record.get('picked_on')
        if callable(self._geometryProvider) and not (
                now is not None and isinstance(mark, dict)
                and now.holds(record['entities'], mark)):
            # DP-8010: Gmsh numbers its entities anew with the bodies
            self._say((self.tr(
                'Selection "%s" was saved with another geometry: a body was '
                'added, moved, removed, renamed or repaired since, or is read '
                'another way.')
                if now is not None and mark else self.tr(
                'It is not known which geometry selection "%s" was saved '
                'with.')) % name + ' ' + self.tr(
                'Its numbers may now belong to other entities. Pick its '
                'entities again and save them.'))
            return False
        if self._picker is not None and self._picker.active:
            self._picker.abort()
        self._pendingFrom = now
        self._pending = tuple(tuple(e) for e in record['entities'])
        self._refreshChips()
        self._say(self.tr('Selection "%s": %d entities.')
                  % (name, len(self._pending)))
        return True

    def deleteSelection(self) -> bool:
        from foammesh.core.gmsh import named_selections as store_

        store, name = self._store(), self._selCombo.currentText()
        if store is None or not store_.delete(store, name):
            self._say(self.tr('Choose a saved entity selection first.'))
            return False
        self.refreshSelections()
        self._say(self.tr('Selection "%s" deleted.') % name)
        return True

    # -- coherence, labels -------------------------------------------------- #

    def runCoherence(self) -> None:
        if self._stillReading():
            return
        controller = self._currentController()
        self._say(self.tr('Removing duplicate entities…'))
        self._start('coherence', controller.coherence)

    def setLabels(self, on: bool) -> None:
        if self._view is None:
            return
        count = self._view.setLabels(bool(on))
        self._say(self.tr('%d labels shown.') % count if on
                  else self.tr('Labels hidden.'))

    # -- the worker --------------------------------------------------------- #

    def _start(self, token: str, work) -> None:
        self._failed = ''

        def run():
            try:
                self._bridge.done.emit(token, work())
            except Exception as error:               # noqa: BLE001
                self._bridge.failed.emit(str(error))

        self._worker = threading.Thread(target=run, name='gmsh-entities',
                                        daemon=True)
        self._worker.start()

    def _onDone(self, token, result) -> None:
        self._worker = None                  # the thread has delivered
        if self._droppedOfBefore():
            return
        again, self._reseedAgain = self._reseedAgain, False
        if token == 'model':
            rows, path = result
            gone, self._goneWhileRead = self._goneWhileRead, False
            if gone and not self._showAgain:
                self._forgetModelFolder()
                return
            if self._showAgain or self._changedSince(self._readFrom):
                # DP-7976: it changed while it was read. A pick that waits
                # is made in the model of the geometry as it is now.
                self._forgetModelFolder()
                self.showModel()
                return
            try:
                self.setModel(rows, path)
            finally:
                self._forgetModelFolder()
            self._say((self._note + ' ' if self._note else '')
                      + self.tr('%d entities.') % len(rows))
            self._note = ''
            self.reseed()
        elif token == 'build':
            gone, self._goneWhileRead = self._goneWhileRead, False
            try:
                if not (gone or self._showAgain) and self._buildStillAlone():
                    self._drawBuild(*result)
            finally:
                self._forgetModelFolder()
        elif token == 'seed':
            self._origins = {int(t): u for t, u in
                             (result.get('origins') or {}).items()}
            self.setGroups(result.get('groups') or [])
            self._sayGroupsTaken()
        elif token == 'groups_load':
            self.setGroups(result or [])
            self._sayGroupsTaken()
        elif token == 'groups':
            self.setGroups(result or [])
            self._say(self.tr('%d physical groups.') % len(self._groups))
            self._sayGroupsTaken()
        elif token == 'coherence':
            self._coherenceRemoved = dict(result['removed'])
            removed = sum(result['removed'].values())
            before, after = result['before'], result['after']
            if any(after[kind] > before[kind] for kind in after):
                # DP-8376. "Removed -51 duplicate entities."
                self._note = self.tr(
                    'Coherence cut the parts into each other where they meet: '
                    '%d entities before, %d after.') % (
                        sum(before.values()), sum(after.values()))
            elif not removed:
                self._note = self.tr('Coherence found no duplicate entities.')
            else:
                self._note = self.tr(
                    'Coherence removed %d duplicate entities.') % removed
            self._say(self._note)
            self.showModel()
        if self._showAgain and not self.busy():
            self.showModel()                # it re-seeds when it lands
        elif again and token != 'model':
            self.reseed()

    def _sayGroupsTaken(self) -> None:
        """DP-8010. Name the groups the changed geometry left no place for."""
        told = getattr(self._controller, 'told_of_groups', None)
        text = told() if callable(told) else ''
        if text:
            self._say(text)

    def _forgetModelFolder(self) -> None:
        folder, self._modelFolder = self._modelFolder, None
        temp_folders.remove(folder)

    #: DP-8794. The worker reads for a case that closed in the meantime.
    _ofBefore: bool = False

    def _droppedOfBefore(self) -> bool:
        """The answer is of the closed case: it is left out, and what was
        asked for in the case open now is done."""
        before, self._ofBefore = self._ofBefore, False
        if before:
            again, self._reseedAgain = self._reseedAgain, False
            self._goneWhileRead = False
            self._forgetModelFolder()
            if self._showAgain:
                self.showModel()
            elif again:
                self.reseed()
        return before

    def _onFailed(self, message: str) -> None:
        if self._ofBefore:
            self._worker = None
            self._droppedOfBefore()
            return
        reading = self._modelFolder is not None
        self._forgetModelFolder()
        self._goneWhileRead = False
        # Plan 48 PA2 (DP-4870): a failed worker never cleared ``_worker``,
        # so ``reseed`` thought it was still running and a client waiting for
        # the panel to settle never saw it do so.
        self._worker = None
        self._failed = message
        self._say(message)
        if self._showAgain:
            self.showModel()
        elif reading:
            self._endWaiting(message)
        else:
            self.followModel()


    # -- the local API (Plan 48 PA2) ------------------------------------------ #

    def api(self):
        return self._api

    def registerApi(self) -> bool:
        """Tell the case session this panel is in a window (idempotent)."""
        from foammesh.core.facade.plan48 import pa2_routes

        session = pa2_routes.case_session_of()
        if session is None:
            return False
        pa2_routes.register(session, pa2_routes.ENTITY_ATTRIBUTE, self._api)
        self.destroyed.connect(
            lambda *_a, s=session, a=self._api: pa2_routes.unregister(
                s, pa2_routes.ENTITY_ATTRIBUTE, a))
        return True

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self.registerApi()
        self.refreshSelections(self._selCombo.currentText())    # DP-8794

    def labelsShown(self) -> bool:
        return self._labels.isChecked()

    def entityRows(self) -> list:
        """The entity table behind picking: what the viewport can pick."""
        if self._picker is None:
            return []
        entity_map = self._picker.map
        rows = []
        for key in entity_map.entities():
            record = entity_map.records.get(key)
            row = {'dim': int(key[0]), 'tag': int(key[1]),
                   'name': entity_map.name_of(key),
                   'chip': entities.chip_text(key, entity_map.name_of(key))}
            if record is not None:
                row.update({'physical': [int(t) for t in record.physical],
                            'centre': [float(v) for v in record.centre],
                            'xyz': (None if record.xyz is None
                                    else [float(v) for v in record.xyz]),
                            'up': [int(t) for t in record.up]})
                if record.midpoint is not None:
                    row['midpoint'] = [float(v) for v in record.midpoint]
                if record.length is not None:
                    row['length'] = float(record.length)
            rows.append(row)
        return rows

    def selectGroup(self, dim: int, tag: int) -> bool:
        """Select the row of a physical group in the table (a click on it)."""
        for row, group in enumerate(self._groups):
            if (group.dim, group.tag) == (int(dim), int(tag)):
                self._table.setCurrentCell(row, 0)
                return True
        return False


class EntityPanelApi:
    """What the Entity panel does for the local API.

    Every method drives the panel's own controls (the same handlers a click
    reaches), runs on the GUI thread and refuses with ``ValueError(reason)``
    in the panel's words. ``core/facade/plan48/pa2_routes.py`` calls them.
    """

    def __init__(self, panel):
        self._panel = panel

    # -- threads ------------------------------------------------------------ #

    def _gui(self, function, *args):
        from foammesh.view.gmsh_tools.window_actions import on_gui_thread
        return on_gui_thread(function, *args)

    def settle(self, timeout: float = 600.0) -> None:
        """Wait until the panel's worker (and what it chains) has delivered."""
        import time
        from PySide6.QtCore import QCoreApplication, QThread

        application = QCoreApplication.instance()
        on_gui = (application is not None
                  and QThread.currentThread() is application.thread())
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if on_gui:
                application.processEvents()
                if self._panel.idle():
                    return
            elif self._gui(self._panel.idle):
                return
            time.sleep(0.01)
        raise ValueError('the Entity panel did not finish in time')

    def _begin(self) -> None:
        self._panel._refused = False
        self._panel._failed = ''

    def _check(self) -> None:
        """Raise the panel's own words when its last control refused."""
        panel = self._panel
        if panel._refused or panel._failed:
            raise ValueError(panel.status())

    # -- reads -------------------------------------------------------------- #

    def state(self) -> dict:
        def read():
            panel = self._panel
            panel.dropOutdated()
            picker = panel.picker()
            return {
                'has_model': panel.hasModel(), 'busy': not panel.idle(),
                'status': panel.status(), 'filter': panel.filterName(),
                'filters': panel.offeredFilters(),
                'picking': bool(picker is not None and picker.active),
                'selection': ([[int(d), int(t)] for d, t in picker.selection]
                              if picker is not None else []),
                'chips': [panel._chips.item(i).text()
                          for i in range(panel._chips.count())],
                'picked': [[int(d), int(t)]
                           for d, t in panel.pickedEntities()],
                'groups': self._groups(),
                'selections': panel.selectionNames(),
                'labels': panel.labelsShown(),
                'labels_drawn': panel._view is not None}
        return self._gui(read)

    def _groups(self) -> list:
        panel = self._panel
        return [{'dim': g.dim, 'tag': g.tag, 'name': g.name,
                 'entities': [[g.dim, int(t)] for t in g.entities],
                 'shared': bool(panel.isShared(g)),
                 'origin': ('Shared' if panel.isShared(g) else 'Gmsh')}
                for g in panel.groups()]

    def entities(self) -> list:
        def read():
            self._panel.dropOutdated()
            return self._panel.entityRows()
        self.settle()                       # DP-8682: a build is being drawn
        return self._gui(read)

    def model_gone(self) -> None:
        """The model was cleared: it goes from the picture too."""
        self._gui(self._panel.modelGone)

    # -- the model, the filter, the picking ---------------------------------- #

    def follow_model(self) -> None:
        """The model was changed, or left half way: the view follows."""
        self._gui(self._panel.followModel)

    def show_model(self) -> dict:
        def start():
            self._begin()
            self._panel.pressShow()
        self._gui(start)
        self.settle()
        self._gui(self._check)
        return self.state()

    def set_filter(self, name: str) -> dict:
        def run():
            panel = self._panel
            if name not in panel.offeredFilters():
                raise ValueError('selection filter %r is not one of %s'
                                 % (name, ', '.join(panel.offeredFilters())))
            panel.setFilter(name)
        self._gui(run)
        return self.state()

    def _picker(self, name=None):
        if ((name or self._panel.filterName()) != entities.CELLS
                and self._panel.dropOutdated()):
            raise ValueError(self._panel.status())
        picker = self._panel.picker()
        if picker is None:
            raise ValueError(self._panel.tr(
                'Show the model first; there is nothing to pick yet.'))
        return picker

    def _click(self, entity, shift: bool) -> None:
        """Click *entity* as the viewport would (a cell of it, or its point)."""
        picker = self._picker()
        entity = (int(entity[0]), int(entity[1]))
        if entity[0] == entities.ELEMENT_DIM:
            # an element is clicked in the mesh the viewport draws, by the
            # path a mouse click takes (Plan 48 PK)
            view = self._panel.meshView()
            if view is None:
                raise ValueError('there is no mesh on screen to pick in')
            view.click_elements([entity[1]], extend=shift)
            return
        record = picker.map.records.get(entity)
        if entity[0] == 0:
            if record is None or record.xyz is None:
                raise ValueError('point %d is not in the model' % entity[1])
            found = picker.click(world=record.xyz, shift=shift)
        else:
            owner = entity
            if entity[0] == 3:
                # a volume is picked through one of its bounding surfaces
                for key, other in picker.map.records.items():
                    if key[0] == 2 and entity[1] in other.up \
                            and picker.map.cells_of(key):
                        owner = key
                        break
            cells = picker.map.cells_of(owner)
            if cells:
                found = picker.click(cell=cells[0], shift=shift)
            elif record is None:
                raise ValueError('%s is not in the model'
                                 % entities.chip_text(entity))
            else:
                # DP-8682. It is there and has nothing drawn: its number says
                # which one is meant, and no click is needed.
                found = entity if picker.select_many(
                    [entity], extend=shift) else None
        if found != entity:
            raise ValueError(
                '%s cannot be picked with the %s filter on'
                % (entities.chip_text(entity), picker.filter.lower()))

    def pick(self, action: str, entities_=None, filter_name=None,
             extend: bool = False) -> dict:
        """Start, click, accept, abort or set a pick (``set`` = all four)."""
        if action != 'abort':
            self.settle()                   # DP-8560: the model may be read
        def run():
            panel = self._panel
            self._begin()
            if action == 'start':
                self._picker(filter_name)
                if filter_name:
                    panel.setFilter(filter_name)
                panel.beginPick()
            elif action == 'click':
                picker = self._picker()
                if not picker.active:
                    raise ValueError('there is no pick in progress')
                for index, entity in enumerate(entities_ or ()):
                    self._click(entity, extend or index > 0)
            elif action == 'drop':
                picker = self._picker()
                for entity in entities_ or ():
                    picker.remove_chip((int(entity[0]), int(entity[1])))
            elif action == 'accept':
                self._picker()
                panel.acceptPick()
                self._check()
            elif action == 'abort':
                self._picker()
                panel.abortPick()
            elif action == 'set':
                self._set(entities_ or (), filter_name)
            else:
                raise ValueError('pick action %r is not one of start, click, '
                                 'drop, accept, abort, set' % action)
        self._gui(run)
        return self.state()

    def _set(self, wanted, filter_name=None) -> None:
        """Pick exactly *wanted*: begin, click each, accept."""
        panel = self._panel
        wanted = [(int(d), int(t)) for d, t in wanted]
        if not wanted:
            raise ValueError('pick at least one entity first')
        if filter_name is None:
            names = {value: name for name, value in entities.FILTERS.items()}
            names[entities.ELEMENT_DIM] = entities.CELLS
            filter_name = names[wanted[0][0]]
        self._picker(filter_name)
        panel.setFilter(filter_name)
        panel.beginPick()
        try:
            for index, entity in enumerate(wanted):
                self._click(entity, index > 0)
        except ValueError:
            panel.abortPick()
            raise
        panel.acceptPick()
        self._check()

    # -- physical groups ------------------------------------------------------ #

    def _group_edit(self, name, wanted, select, method) -> dict:
        def start():
            panel = self._panel
            self._begin()
            if wanted:
                self._set(wanted)
            if select is not None and not panel.selectGroup(*select):
                raise ValueError(panel.tr('Select a group in the table '
                                          'first.'))
            if name is not None:
                panel._name.setText(str(name))
            getattr(panel, method)()
            self._check()
        # DP-8560. The model another panel had shown was still being read
        # (Build's Show model): the edit was dropped and answered "accepted".
        self.settle()
        self._gui(start)
        self.settle()
        self._gui(self._check)
        return self.state()

    def add_group(self, name, entities_=None) -> dict:
        return self._group_edit(name, entities_, None, 'addGroup')

    def set_members(self, dim, tag, entities_=None) -> dict:
        return self._group_edit(None, entities_, (dim, tag), 'setMembers')

    def rename_group(self, dim, tag, name) -> dict:
        return self._group_edit(name, None, (dim, tag), 'renameGroup')

    def remove_group(self, dim, tag) -> dict:
        return self._group_edit(None, None, (dim, tag), 'removeGroup')

    def reload_groups(self) -> dict:
        def start():
            self._begin()
            self._panel.loadGroups()
        self.settle()                                        # DP-8560
        self._gui(start)
        self.settle()
        self._gui(self._check)
        return self.state()

    # -- coherence, labels ----------------------------------------------------- #

    def coherence(self) -> dict:
        def start():
            self._begin()
            self._panel._coherenceRemoved = {}
            self._panel.runCoherence()
        self.settle()                                        # DP-8560
        self._gui(start)
        self.settle()
        self._gui(self._check)
        state = self.state()
        state['removed'] = {str(k): int(v) for k, v in
                            self._panel._coherenceRemoved.items()}
        return state

    def set_labels(self, shown: bool) -> dict:
        def run():
            self._panel._labels.setChecked(bool(shown))
            if shown:
                self._panel._intoView()
        self._gui(run)
        return self.state()

    # -- named selections ------------------------------------------------------ #

    def selection_records(self) -> list:
        def read():
            from foammesh.core.gmsh import named_selections as store_

            store = self._panel._store()
            if store is None:
                return []
            loaded = store_.load(store)
            return [{'name': name, 'entities': record.get('entities') or [],
                     'created': record.get('created')}
                    for name, record in sorted(loaded.items())
                    if record.get('kind') == store_.ENTITY]
        return self._gui(read)

    def save_selection(self, name, entities_=None) -> dict:
        def run():
            panel = self._panel
            self._begin()
            if entities_:
                self._set(entities_)
            panel._selName.setText(str(name))
            if not panel.saveSelection():
                raise ValueError(panel.status())
        self.settle()                                        # DP-8560
        self._gui(run)
        return self.state()

    def _choose_selection(self, name) -> None:
        panel = self._panel
        index = panel._selCombo.findText(str(name))
        if index < 0:
            raise ValueError(panel.tr('Choose a saved entity selection '
                                      'first.'))
        panel._selCombo.setCurrentIndex(index)

    def show_selection(self, name) -> dict:
        def run():
            self._choose_selection(name)
            if not self._panel.showSelection():
                raise ValueError(self._panel.status())
        self._gui(run)
        return self.state()

    def delete_selection(self, name) -> dict:
        def run():
            self._choose_selection(name)
            if not self._panel.deleteSelection():
                raise ValueError(self._panel.status())
        self._gui(run)
        return self.state()
