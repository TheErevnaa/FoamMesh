#!/usr/bin/env python
# -*- coding: utf-8 -*-

from typing import Optional

from PySide6.QtCore import QObject, Signal, Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QColorDialog, QHeaderView, QMenu, QTreeWidgetItem, QVBoxLayout, QWidget)

from foammesh.app import app
from foammesh.rendering.actor_info import (
    DisplayMode, Properties, RegionMarkerActor)
from widgets.rendering.rendering_widget import RenderingWidget
from .mesh_quality_info import MeshQualityInfo

from .opacity_dialog import OpacityDialog
from foammesh.view.theming.metrics import GAP
from .display_item import DisplayItem, Column
from .cut_tool import CutTool, sceneBounds
from .section_panel import CutType
from widgets.async_dialog import popupMenu


def countedPartIds(items) -> list:
    """The row ids the parts chip counts: the parts of the model on screen.

    DP-679. A snappy case with one imported STL read "2 of 2 parts shown"
    once a region seed existed, because the seed's marker is a row too. A
    seed is a landmark the user placed, not a part of what they imported, and
    a row ``DisplayControl.hide`` took out of the scene is not on screen at
    all; neither is counted. Both keep their rows.
    """
    return [key for key, item in items.items()
            if not item.isHidden()
            and not isinstance(item.actorInfo(), RegionMarkerActor)]


def _rowHidden(item) -> bool:
    """Whether `DisplayControl.hide` took this row's props out of the scene."""
    isHidden = getattr(item, 'isHidden', None)
    return bool(isHidden()) if callable(isHidden) else False


class ContextMenu(QMenu):
    showActionTriggered = Signal()
    hideActionTriggered = Signal()
    opacitySelected = Signal(float)
    colorPicked = Signal(QColor)
    noCutActionTriggered = Signal(bool)
    isolateActionTriggered = Signal()
    showAllActionTriggered = Signal()

    wireframeDisplayModeSelected = Signal()
    surfaceDisplayModeSelected = Signal()
    surfaceEdgeDisplayModeSelected = Signal()

    def __init__(self, parent):
        super().__init__(parent)

        self._opacityDialog = OpacityDialog(app.window)
        self._colorDialog = QColorDialog(app.window)
        self._colorDialog.setWindowModality(Qt.WindowModality.ApplicationModal)
        self._properties = None

        self._showAction = self.addAction(self.tr('Show'), lambda: self.showActionTriggered.emit())
        self._hideAction = self.addAction(self.tr('Hide'), lambda: self.hideActionTriggered.emit())
        self._opacityAction = self.addAction(self.tr('Opacity'), self._openOpacityDialog)
        self._colorAction = self.addAction(self.tr('Colour'), self._openColorDialog)

        displayMenu = self.addMenu(self.tr('Display mode'))
        self._wireFrameDisplayAction = displayMenu.addAction(
            self.tr('Wireframe'), lambda: self.wireframeDisplayModeSelected.emit())
        self._surfaceDisplayAction = displayMenu.addAction(
            self.tr('Surface'), lambda: self.surfaceDisplayModeSelected.emit())
        self._surfaceEdgeDisplayAction = displayMenu.addAction(
            self.tr('Surface with edges'), lambda: self.surfaceEdgeDisplayModeSelected.emit())

        self._noCutAction = self.addAction(self.tr('No cut'), self._noCutActionTriggered)

        self.addSeparator()
        # Right-clicking the thing itself is the natural verb. This menu has
        # always existed and was offered only on the tree, where you have to
        # know a part's name before you can act on it.
        self._isolateAction = self.addAction(
            self.tr('Isolate'), lambda: self.isolateActionTriggered.emit())
        self._showAllAction = self.addAction(
            self.tr('Show all'), lambda: self.showAllActionTriggered.emit())

        self._wireFrameDisplayAction.setCheckable(True)
        self._surfaceDisplayAction.setCheckable(True)
        self._surfaceEdgeDisplayAction.setCheckable(True)
        self._noCutAction.setCheckable(True)

        for action, name in (
                (self._showAction, 'partShow'), (self._hideAction, 'partHide'),
                (self._opacityAction, 'partOpacity'),
                (self._colorAction, 'partColour'),
                (self._wireFrameDisplayAction, 'partWireframe'),
                (self._surfaceDisplayAction, 'partSurface'),
                (self._surfaceEdgeDisplayAction, 'partSurfaceEdges'),
                (self._noCutAction, 'partNoCut'),
                (self._isolateAction, 'partIsolate'),
                (self._showAllAction, 'partShowAll')):
            action.setObjectName(name)

        self._connectSignalsSlots()

    def execute(self, pos, properties: Properties):
        self._properties = properties

        self._showAction.setVisible(not properties.visibility)
        self._hideAction.setVisible(properties.visibility is None or properties.visibility)
        self._wireFrameDisplayAction.setChecked(properties.displayMode == DisplayMode.WIREFRAME)
        self._surfaceDisplayAction.setChecked(properties.displayMode == DisplayMode.SURFACE)
        self._surfaceEdgeDisplayAction.setChecked(properties.displayMode == DisplayMode.SURFACE_EDGE)
        self._noCutAction.setChecked(properties.cutEnabled is False)

        # Plan 50 IP19: shown without a nested event loop.
        popupMenu(self, pos)

    def _connectSignalsSlots(self):
        self._opacityDialog.accepted.connect(lambda: self.opacitySelected.emit(self._opacityDialog.opacity()))
        self._colorDialog.accepted.connect(lambda: self.colorPicked.emit(self._colorDialog.selectedColor()))

    def _openOpacityDialog(self):
        self._opacityDialog.setOpacity(self._properties.opacity)
        self._opacityDialog.show()

    def _openColorDialog(self):
        default = (
            QColor(app.themeManager.tokens.value('foreground.primary'))
            if app.themeManager is not None and app.themeManager.tokens is not None
            else self.parentWidget().palette().color(
                self.parentWidget().foregroundRole())
            if self.parentWidget() is not None else QColor()
        )
        self._colorDialog.setCurrentColor(default if self._properties.color is None else self._properties.color)
        self._colorDialog.show()

    def _noCutActionTriggered(self):
        self.noCutActionTriggered.emit(not self._properties.cutEnabled)


class _MeshNews(QObject):
    """DP-8750. Says that the mesh on screen is another one (True), or went
    (False): what is drawn from a mesh, and is no part of the list, goes on
    this. Apart, for a new mesh is put in with the control's signals held."""

    changed = Signal(bool)


class DisplayControl(QObject):
    selectedActorsChanged = Signal(list)
    #: (shown, total) for the parts chip, so isolation is never invisible.
    visibilityChanged = Signal(int, int)
    #: The set of parts changed. The viewport overlay used to be filled only
    #: from the mesh-load path, so a geometry import produced an empty parts
    #: list and closing a case left the previous one on screen. Anything that
    #: adds, drops or replaces an actor says so here and the overlay rebuilds.
    partsChanged = Signal()

    def __init__(self, ui):
        super().__init__()

        self._ui = ui
        self._list = ui.actors
        self._view: RenderingWidget = ui.renderingView
        # Plan 48 OP. Translucent Gmsh surfaces (no part of this list) and a
        # change of the route's Surface opacity reopen the question of peeling.
        from foammesh.rendering import actor_info
        actor_info.addTranslucencyHook(self._updateTransparency)

        self._cutTool = CutTool(ui)
        self._meshQualityInfo = MeshQualityInfo(ui)
        self._menu = ContextMenu(self._list)
        self._meshNews = _MeshNews(self)
        self.meshChanged = self._meshNews.changed
        self.meshChanged.connect(self._meshQualityInfo.meshChanged)
        self.meshChanged.connect(self._cutTool.meshChanged)
        self._elements = self._makeElementDisplay(ui)

        self._items: dict[str, DisplayItem] = {}
        self._groups: dict[tuple[str, ...], QTreeWidgetItem] = {}
        self._selectedItems: list[DisplayItem] = []
        self._workingStep = 0
        self._displayStep = 0
        #: Isolation has to be visibly temporary. A user who forgets they
        #: isolated something reads a partial mesh as a broken one.
        self._isolated = False
        #: DP-2743. Rows a view mode brought back into the scene.
        self._broughtInByMode = set()

        self._list.setColumnWidth(Column.COLOR_COLUMN, 20)

        self._list.header().setSectionResizeMode(Column.NAME_COLUMN, QHeaderView.ResizeMode.Stretch)
        self._list.header().setSectionResizeMode(Column.TYPE_COLUMN, QHeaderView.ResizeMode.ResizeToContents)

        self._connectSignalsSlots()

    def _makeElementDisplay(self, ui):
        """Plan 42 SG9. The Elements group of the Display popover.

        One panel for both engines. The rail's Display popover takes it from
        ``ui.elementDisplayPanel``; it draws the producer's actors in the same
        viewport and follows the Section tool.
        """
        from .element_display_panel import ElementDisplayPanel, sceneSource

        panel = ElementDisplayPanel(self._view)
        panel.setSourceProvider(lambda: sceneSource(
            getattr(getattr(app, 'window', None), 'meshManager', None)))
        panel.setLegendSink(self.addLegend, self.removeLegend)
        panel.attachSection(self._cutTool)
        self.partsChanged.connect(panel.sceneChanged)
        self.meshChanged.connect(panel.meshChanged)
        try:
            ui.elementDisplayPanel = panel
        except AttributeError:
            pass
        return panel

    def elementDisplay(self):
        """The Elements group (Plan 42 SG9)."""
        return self._elements

    def setEnabled(self, enabled):
        self._ui.displayControl.setEnabled(enabled)

    def isEnabled(self):
        return self._ui.displayControl.isEnabled()

    def add(self, actorInfo):
        if actorInfo.id() in self._items:
            item = self._items[actorInfo.id()]
            # Plan 35 CR3 step 10: the new actor's precomputed surface and
            # outline come across with its data.
            item.actorInfo().setDataSet(actorInfo.dataSet(), like=actorInfo)
            item.setHidden(False)
            # DP-2743. Its owner put it back; a mode no longer holds it.
            self.__dict__.get('_broughtInByMode', set()).discard(
                actorInfo.id())

            actorInfo = item.actorInfo()
        else:
            actorInfo.sourceChanged.connect(self._actorSourceUpdated)
            silhouetteChanged = getattr(actorInfo, 'silhouetteChanged', None)
            if silhouetteChanged is not None:
                silhouetteChanged.connect(self.refreshView)

            item = DisplayItem(actorInfo)
            self._items[actorInfo.id()] = item
            parent = self._groupItem(actorInfo)
            if parent is None:
                self._list.addTopLevelItem(item)
            else:
                parent.addChild(item)

        for prop in actorInfo.renderProps():
            self._view.addActor(prop)

        self.partsChanged.emit()
        return actorInfo

    #: Zones used to sit in the same flat list as the boundary patches, so a
    #: two-zone case meant reading every row to find the two that mattered.
    #: The grouping is already in the actor ids -- ``region:category:name``.
    #: DP-711. `regions` holds the named pieces of a mesh whose regions carry
    #: no cell zones -- the fluid and solid of a snappy multi-region mesh.
    ZONE_GROUPS = {'cellZones': 'Cell Zones', 'faceZones': 'Face Zones',
                   'regions': 'Regions'}

    def _groupPath(self, actorInfo) -> tuple[str, ...]:
        # A region seed marker is a landmark in the scene, not a patch of a
        # mesh region. Its id is `region:<id>`, which the rule below read as
        # region `region`, category `boundary`, so every seed in the case was
        # filed under an invented `region` heading with `Boundaries` under it.
        if isinstance(actorInfo, RegionMarkerActor):
            return ()
        parts = str(actorInfo.id()).split(':')
        if len(parts) == 3:
            region, category, _name = parts
        elif len(parts) == 2 and parts[0] in self.ZONE_GROUPS:
            region, category = '', parts[0]
        elif len(parts) == 2:
            region, category = parts[0], (
                'internalMesh' if parts[1] == 'internalMesh' else 'boundary')
        else:
            # A single-region patch, or an imported geometry actor. Nesting
            # those under an invented heading would be noise, not structure.
            return ()

        path = (region,) if region else ()
        if category in self.ZONE_GROUPS:
            return path + (self.ZONE_GROUPS[category],)
        if category == 'boundary':
            return path + (self.tr('Boundaries'),)
        return path

    def _groupItem(self, actorInfo):
        path = self._groupPath(actorInfo)
        if not path:
            return None

        parent = None
        for depth in range(len(path)):
            key = path[:depth + 1]
            node = self._groups.get(key)
            if node is None:
                node = QTreeWidgetItem([path[depth]])
                # R26. This used to clear `ItemIsSelectable`, so the heading
                # rows -- the region, `Boundaries`, `Cell Zones` -- could not
                # be selected and therefore could not be acted on. MEASURED
                # after the base grid: the opaque block hid the STL entirely,
                # switching all six of its faces (xMin..zMax) off changed the
                # chip to "7 of 13 parts shown" and not one pixel of the
                # render, because `internalMesh` -- the block's own volume --
                # is a separate part sitting behind them; and hiding the
                # parent `fluid` row, the one row that covers both, did
                # nothing at all because it was not selectable. A heading
                # stands for everything under it, so it is selected and hidden
                # like anything else.
                if parent is None:
                    self._list.addTopLevelItem(node)
                else:
                    parent.addChild(node)
                node.setExpanded(True)
                self._groups[key] = node
            parent = node
        return parent

    def remove(self, actorInfo):
        item = self._items.pop(str(actorInfo.id()), None)
        if item is None:
            return

        parent = item.parent()
        if parent is None:
            index = self._list.indexOfTopLevelItem(item)
            if index > -1:
                self._list.takeTopLevelItem(index)
        else:
            parent.removeChild(item)

        for prop in item.actorInfo().renderProps():
            self._view.removeActor(prop)
        del item
        self.partsChanged.emit()

    def removeAll(self, actorInfos):
        """Take the parts of a scene that is going away out in one step.

        DP-7662. One at a time, each part left the tree, the view and every
        listener's list on its own: MEASURED, 0.8 s of the window's thread to
        close a mesh of 1,000 patches. Nothing is painted in between, and the
        change is announced once.
        """
        going = {}
        for actorInfo in actorInfos:
            key = str(actorInfo.id())
            if key in self._items:
                going[key] = self._items.pop(key)
        if not going:
            return

        painted = self._list.updatesEnabled()
        self._list.setUpdatesEnabled(False)
        try:
            if self._items:
                for item in going.values():
                    parent = item.parent()
                    if parent is not None:
                        parent.removeChild(item)
                        continue
                    index = self._list.indexOfTopLevelItem(item)
                    if index > -1:
                        self._list.takeTopLevelItem(index)
            else:
                self._list.clear()
                self._groups = {}
                self._selectedItems = []
        finally:
            self._list.setUpdatesEnabled(painted)
        for item in going.values():
            for prop in item.actorInfo().renderProps():
                self._view.removeActor(prop)
        going.clear()
        self.partsChanged.emit()

    def hide(self, actorInfo):
        item = self._items[actorInfo.id()]
        for prop in item.actorInfo().renderProps():
            self._view.removeActor(prop)
        item.setHidden(True)
        self.__dict__.get('_broughtInByMode', set()).discard(actorInfo.id())

    def reveal(self, actorInfo) -> bool:
        """Put back in the scene a part `hide` took out; whether it was.

        Plan 50 IP1. `add` does the same for an actor it already holds, and
        hands the actor its own data again on the way (``setDataSet``),
        which re-runs every pipeline of the model for nothing; this only
        puts the props back.
        """
        item = self._items.get(actorInfo.id())
        if item is None or not item.isHidden():
            return False
        for prop in item.actorInfo().renderProps():
            self._view.addActor(prop)
        item.setHidden(False)
        self.partsChanged.emit()
        return True

    def isShown(self, actorInfo) -> bool:
        """Whether ``actorInfo`` is in the scene: added and not `hide`-den."""
        item = self._items.get(actorInfo.id())
        if item is None:
            item = self._items.get(str(actorInfo.id()))
        return item is not None and not item.isHidden()

    def refreshView(self):
        self._view.refresh()

    def view(self) -> RenderingWidget:
        """The viewport, for a handle that takes its own mouse events."""
        return self._view

    def addOverlay(self, actor):
        """Add a transient viewport actor without exposing it in Display Control."""
        self._view.addActor(actor)
        self._view.refresh()

    def removeOverlay(self, actor):
        """Remove a transient viewport actor previously added with addOverlay."""
        self._view.removeActor(actor)
        self._view.refresh()

    def addLegend(self, key, bar):
        """Put a scalar bar in the viewport's stack of legends (Plan 39 VI15).

        The overlay layout places it: two legends never share a corner.
        """
        self._view.addLegend(key, bar)
        self._view.refresh()

    def removeLegend(self, key):
        self._view.removeLegend(key)
        self._view.refresh()

    def fitView(self):
        # DP-736. A load's fit: the view decides whether the model is the one
        # its Back/Forward history was recorded on (record the refit) or not
        # (clear the history). A bare fitCamera recorded nothing.
        frameScene = getattr(self._view, 'frameScene', None)
        if frameScene is None:
            self._view.fitCamera()
        else:
            frameScene()

    def orientIsometric(self):
        """Frame the scene from the isometric preset (G4).

        The preset fits after it turns, so this both aims and frames. It goes
        through the scene fit (DP-736): the preset alone pushed the camera it
        replaced, which after a load of another model aimed at the old one.
        """
        frameScene = getattr(self._view, 'frameScene', None)
        if frameScene is None:
            self._view.setViewPreset('isometric')
        else:
            frameScene('isometric')

    def openedStepChanged(self, step):
        self._workingStep = int(step)
        self.sceneChanged()

    def currentStepChanged(self, step):
        self._displayStep = int(step)
        self.sceneChanged()

    def sceneChanged(self):
        """Re-decide which inspection tools the scene on screen can support.

        Both tools used to be gated on workflow step alone -- the section plane
        at ``BASE_GRID``, the quality controls at ``CASTELLATION``. An *opened*
        mesh reaches neither step, so a user who loaded a polyMesh got no
        section plane and no quality controls at all, on precisely the meshes
        people open in order to inspect them.

        Content is the honest gate: a section needs something with bounds, a
        cell-quality threshold needs a volume mesh. Both are facts about the
        scene rather than about how the mesh got there.
        """
        hasScene = sceneBounds() is not None
        hasMesh = self._sceneHasMesh()

        if hasScene:
            if self._cutTool.isVisible():
                self._cutTool.updateBounds()
            else:
                self._cutTool.show()
        elif self._cutTool.isVisible():
            self._cutTool.hide()

        if hasMesh:
            # Plan 41 GN13. Every content change, not only the first: a new
            # mesh may be measured by other metrics (Gmsh's, not OpenFOAM's).
            self._meshQualityInfo.show()
        elif self._meshQualityInfo.isVisible():
            self._meshQualityInfo.hide()

        # DP-136. Peeling was re-decided only when somebody moved the opacity
        # slider, so a scene that arrived already carrying a translucent part
        # -- which is now how an enclosure arrives -- was drawn in whatever
        # order its props happened to sit in. A content change is exactly when
        # the question needs asking again.
        self._updateTransparency()

    def _sceneHasMesh(self):
        manager = getattr(app.window, 'meshManager', None)
        if manager is None:
            return False
        isEmpty = getattr(manager, 'isEmpty', None)
        return not isEmpty() if isEmpty is not None else False

    def clear(self):
        self._ui.rendering.setChecked(True)
        self._cutTool.hide()
        self._cutTool.forgetModel()
        self._meshQualityInfo.hide()
        self._meshQualityInfo.forgetLimits()
        self._list.clear()
        self._view.clear()
        self._items = {}
        self._groups = {}
        self._selectedItems = []
        self._isolated = False
        self._broughtInByMode = set()
        self.partsChanged.emit()

    def applyTheme(self, tokens):
        self._meshQualityInfo.applyTheme(tokens)
        self._cutTool.applyTheme(tokens)
        for item in self._items.values():
            item.actorInfo().applyTheme(tokens)
        self._view.refresh()

    def cutTool(self):
        return self._cutTool

    def meshQualityInfo(self):
        return self._meshQualityInfo

    def setSelectedActors(self, ids: list[str]):
        """Show the selection service's answer, for the parts it answers for.

        This used to clear the whole row list first, so a part the service
        holds no entity for - a mesh boundary - lost its selection the moment
        a part it does hold joined it, and the control and the service then
        disagreed about what was selected. A row outside what the service
        governs is nobody's business but the user's.
        """
        wanted = {str(value) for value in ids}
        governed = app.selectionService.governed_actor_ids()
        for key, item in list(self._items.items()):
            try:
                if key in wanted:
                    item.setSelected(True)
                elif key in governed:
                    item.setSelected(False)
            except RuntimeError:
                # DP-2109.  The selection service is app-wide and keeps the
                # renderer of the last manager that bound one; a row whose
                # window has been deleted is not the service's to light.
                self._items.pop(key, None)
        # A heading has no actor, so it is not in the loop above; leaving it
        # lit while every part under it has just been deselected is the same
        # control keeping its own idea of the selection that this package
        # exists to end. Headings over parts the service does not govern are
        # left alone, like the parts themselves.
        for node in self._groups.values():
            if not node.isSelected():
                continue
            parts = {item.actorInfo().id()
                     for item in self._displayItems([node])}
            if parts and parts <= governed and not parts & wanted:
                node.setSelected(False)

    def selectedItemsChanged(self):
        """Announce every part the selection covers, headings expanded.

        A heading row - `Boundaries`, or a region - is not a part and has no
        actor of its own, so walking the parts answered a heading selection
        with an empty list: measured live as "selecting a row in the
        Boundaries group of the display control gives no viewport highlight".
        A heading stands for what is under it here, exactly as it does for
        Show, Hide and Isolate (R26).
        """
        selected = {item.actorInfo().id()
                    for item in self._displayItems(self._list.selectedItems())}
        ids = []
        for key, item in self._items.items():
            item.actorInfo().setHighlighted(key in selected)
            if key in selected:
                ids.append(key)

        self.selectedActorsChanged.emit(ids)
        self._view.refresh()

    def _connectSignalsSlots(self):
        self._ui.rendering.toggled.connect(app.renderingToggled)
        self._list.customContextMenuRequested.connect(self._showContextMenu)
        self._list.itemSelectionChanged.connect(self.selectedItemsChanged)
        self._view.customContextMenuRequested.connect(self._showContextMenuOnRenderingView)
        self._view.actorPicked.connect(self._actorPicked)
        self._menu.showActionTriggered.connect(self._showActors)
        self._menu.hideActionTriggered.connect(self._hideActors)
        self._menu.opacitySelected.connect(self._applyOpacity)
        self._menu.colorPicked.connect(self._applyColor)
        self._menu.wireframeDisplayModeSelected.connect(self._displayWireframe)
        self._menu.surfaceDisplayModeSelected.connect(self._displaySurface)
        self._menu.surfaceEdgeDisplayModeSelected.connect(self._displayWireSurfaceWithEdges)
        self._menu.noCutActionTriggered.connect(self._applyCutOption)
        self._menu.isolateActionTriggered.connect(lambda: self.isolate())
        self._menu.showAllActionTriggered.connect(self.showAll)

    def _executeContextMenu(self, pos):
        properties = self._selectedItemsInfo()
        if properties is None:
            return

        self._menu.execute(pos, properties)

    def _showContextMenu(self, pos):
        self._executeContextMenu(self._list.mapToGlobal(pos))

    def _showContextMenuOnRenderingView(self, pos):
        #  VTK ignores device pixel ratio and uses real pixel values only
        ratio = app.qApplication.primaryScreen().devicePixelRatio()
        x = pos.x() * ratio
        y = (self._view.height() - pos.y() - 1) * ratio
        actor = self._view.pickActor(x, y)
        if actor:
            self._actorPicked(actor, False, False, True)
            self._executeContextMenu(self._view.mapToGlobal(pos))

    def _displayItems(self, items) -> list:
        """Every part under a selection, group headings expanded (R26).

        A heading row is not a part and has no `ActorInfo`; it stands for the
        parts beneath it. Selecting `fluid` and choosing Hide has to reach
        `fluid:internalMesh` and every boundary under it, which is the only
        way to uncover the geometry the block is drawn on top of.
        """
        resolved = {}
        pending = list(items)
        while pending:
            item = pending.pop(0)
            if isinstance(item, DisplayItem):
                resolved.setdefault(item.actorInfo().id(), item)
                continue
            pending.extend(item.child(index)
                           for index in range(item.childCount()))
        return list(resolved.values())

    def _selectedItemsInfo(self) -> Optional[Properties]:
        items = self._displayItems(self._list.selectedItems())
        if not items:
            return None

        self._selectedItems = []
        baseProp: Properties = items[0].actorInfo().properties()
        properties = Properties(baseProp.visibility,
                                baseProp.opacity,
                                baseProp.color,
                                baseProp.displayMode,
                                baseProp.cutEnabled,
                                baseProp.highlighted)

        for item in items:
            self._selectedItems.append(item)
            properties.merge(item.actorInfo().properties())

        return properties

    def _showActors(self):
        for item in self._selectedItems:
            item.setActorVisible(True)

        self._visibilityChanged()

    def _hideActors(self):
        for item in self._selectedItems:
            item.setActorVisible(False)

        self._visibilityChanged()

    def isolate(self, ids=None):
        """Show only these parts. Everything else is hidden, not removed.

        DP-2744. A volume's exterior draws its boundary patches' faces
        (Plan 39 VI4, `PatchSkin`), so isolating a selected volume used to
        hide those patches -- "1 of 1 hidden" -- while every one of their
        faces stayed on screen in the volume's own selection highlight. The
        patches a kept volume draws are kept with it; a row this control
        took out of the scene is no part to hide. DP-9342: a region seed
        marker goes too, so that only the chosen part is on screen; *Show
        all* brings it back.
        """
        keep = set(ids) if ids is not None else set(self.selectedActorIds())
        if not keep:
            return False
        # Left as they are, not shown: Quality hides the patches so the
        # colouring is not covered, and isolating the volume keeps that.
        drawn = self._patchesDrawnBy(keep) - keep

        for key, item in self._items.items():
            if key in keep:
                item.setActorVisible(True)
            elif key in drawn or _rowHidden(item):
                continue
            else:
                item.setActorVisible(False)
        self._isolated = True
        self._visibilityChanged()
        return True

    def _patchesDrawnBy(self, volumes) -> set:
        """The patch ids whose faces the exteriors of ``volumes`` draw.

        A region's volume (``internalMesh``) is drawn as its exterior
        surface, which is exactly its boundary patches' faces -- skinned
        (`PatchSkin`) or not -- so those patches go with it.
        """
        manager = getattr(app.window, 'meshManager', None)
        drawn = set()
        try:
            skins = getattr(manager, 'skins', None)
            for skin in (skins() if callable(skins) else ()):
                if str(skin.volume().id()) in volumes:
                    drawn.update(str(patch.id()) for patch in skin.patches())
            regions = getattr(manager, 'regions', None)
            patchIds = getattr(manager, 'patchIds', None)
            patches = set(map(str, patchIds())) if callable(patchIds) else set()
            for ids in (regions().values() if callable(regions) else ()):
                ids = [str(key) for key in ids]
                if any(key in volumes and key.endswith('internalMesh')
                       for key in ids):
                    drawn.update(key for key in ids if key in patches)
        except Exception:                                    # noqa: BLE001
            return set()
        return drawn

    def hiddenActorCount(self) -> int:
        """How many parts are in the scene but not on screen.

        DP-353. `Show all` had no way to say what it had just done, because
        the only thing that knew was this dictionary. The count is the
        difference the press makes, and a press that makes none is worth
        saying out loud too.

        DP-2744. Only the parts the chip counts (`countedPartIds`): a row
        `hide` took out of the scene -- the geometry under a mesh -- and a
        region seed marker are not brought back by Show all, so "3 were
        hidden" over a one-patch mesh counted two things it never showed.
        """
        return sum(1 for key in countedPartIds(self._items)
                   if not self._items[key].isActorVisible())

    def showAll(self):
        for item in self._items.values():
            item.setActorVisible(True)
        forget = getattr(getattr(app.window, 'meshManager', None),
                         'forgetHidden', None)
        if callable(forget):
            forget()                                            # DP-8786
        self._isolated = False
        self._visibilityChanged()

    def selectParts(self, keys, additive: bool = False) -> list[str]:
        """Select parts named by id, as a viewport click on them would.

        DP-712 (viewport audit 0925 F2/F3). The overlay's rows are the parts
        a user is looking at, so a click on one selects it -- Ctrl adds to or
        removes from the selection -- and Fit and Isolate then act on it
        through ``selectedActorIds`` like any other selection. It selects
        the part's row exactly as a pick in the viewport does
        (`_actorPicked`), so a part the selection service holds an entity for
        reaches the service by the same road -- the geometry manager forwards
        `selectedActorsChanged` to it -- and every view of it agrees.
        """
        keys = [str(key) for key in keys if str(key) in self._items]
        if not additive:
            self._list.clearSelection()
        for key in keys:
            item = self._items[key]
            item.setSelected(not item.isSelected() if additive else True)
        return self.selectedActorIds()

    def setVisibilities(self, mapping: dict) -> int:
        """Show and hide many parts in one step; ids not held are skipped.

        DP-711. The Region picker turns one tick into a visibility for every
        part of a region. Setting them row by row would repaint and recount
        once per row; this repaints once. Returns how many ids it held.
        """
        held = 0
        for key, visible in mapping.items():
            item = self._items.get(key)
            if item is None:
                continue
            item.setActorVisible(bool(visible))
            held += 1
        # Show all reads this flag: parts a picker hid are parts to bring back.
        self._isolated = any(not item.isActorVisible()
                             for item in self._items.values())
        self._visibilityChanged()
        return held

    def partIds(self) -> list[str]:
        """DP-2745. The id of every part this control holds, as the local
        API names them."""
        return [str(key) for key in self._items]

    def partStates(self) -> dict:
        """DP-6555. ``id -> {visible, color, opacity, display_mode}`` of
        every part, as the Parts list and the view hold it now (a row hidden
        or recoloured by hand, Isolate and Show all included)."""
        modes = {mode: name for name, mode in self._PLAN_DISPLAY_MODES.items()}
        states = {}
        for key, item in self._items.items():
            info = item.actorInfo()
            colour = info.color()
            states[str(key)] = {
                'visible': bool(item.isActorVisible()),
                'color': QColor(colour).name() if colour is not None else None,
                'opacity': float(info.opacity()),
                'display_mode': modes.get(info.displayMode())}
        return states

    def setPartColour(self, key, colour) -> None:
        """Colour one part, swatch included, as its row's colour pick does."""
        self._items[key].setActorColor(colour)
        self._view.refresh()

    def setPartsDisplayMode(self, keys, mode) -> list[str]:
        """Draw these parts in ``mode`` and leave the selection as it is.

        DP-2854. The local API's display mode selected the parts first, as a
        right-click on a row does, so each repainted in the selection's
        accent colour and a colour just set read as lost -- while the chip
        said "Selection: none", because the API never made a selection a
        person could see. A part keeps its own colour, and a part the person
        has selected keeps its selection cue. Ids not held are skipped.
        """
        if isinstance(mode, str):
            mode = self._PLAN_DISPLAY_MODES[mode]
        done = []
        for key in keys:
            item = self._items.get(str(key))
            if item is None:
                continue
            item.actorInfo().setDisplayMode(mode)
            done.append(str(key))
        self._view.refresh()
        return done

    def setPartOpacity(self, key, opacity: float) -> None:
        self._items[key].actorInfo().setOpacity(float(opacity))
        self._view.refresh()

    _PLAN_DISPLAY_MODES = {
        'wireframe': DisplayMode.WIREFRAME,
        'surface': DisplayMode.SURFACE,
        'surface_edge': DisplayMode.SURFACE_EDGE,
    }

    def applyViewPlan(self, plan) -> int:
        """Put the whole scene into the state a view mode asked for.

        CP-09 item 5. Everything above this line works on *the selection*:
        ``_displayWireframe`` and friends change the rows you have clicked,
        which is right for "make this patch wireframe" and useless for "show
        me the boundary mesh", because that means acting on parts the user has
        not selected and must not have to. A plan names the ids, so the mode
        does not disturb -- or depend on -- what happens to be selected.

        Returns how many of the plan's actors this control actually holds; a
        plan naming nothing present changes nothing, which is what lets the
        window report an empty mode rather than blanking the viewport.
        """
        mode = self._PLAN_DISPLAY_MODES.get(getattr(plan, 'display_mode', ''))
        visible = [key for key in plan.visible if key in self._items]
        # DP-2743. Showing a mesh takes the geometry's rows out of the scene
        # (`hide`), and a visibility flag on an actor the renderer no longer
        # holds draws nothing: Geometry mode said "showing 2 geometry parts"
        # over an empty viewport. A mode that names such a row brings its
        # props back, and the next mode that does not name it takes them out
        # again, so leaving Geometry restores the mesh's own picture.
        brought = self.__dict__.setdefault('_broughtInByMode', set())
        for key in tuple(brought):
            item = self._items.get(key)
            if item is None:
                brought.discard(key)
            elif key not in plan.visible:
                for prop in item.actorInfo().renderProps():
                    self._view.removeActor(prop)
                item.setHidden(True)
                brought.discard(key)
        for key in plan.visible:
            item = self._items.get(key)
            if item is None:
                continue
            if _rowHidden(item):
                for prop in item.actorInfo().renderProps():
                    self._view.addActor(prop)
                item.setHidden(False)
                brought.add(key)
            item.setActorVisible(True)
            if mode is not None:
                item.actorInfo().setDisplayMode(mode)
        for key in plan.hidden:
            item = self._items.get(key)
            if item is not None:
                item.setActorVisible(False)
        # Isolation is a *user* state ("show only what I picked") and the Show
        # All button reads it. A mode hides things too, so the flag has to
        # follow, or Show all would look spent while parts are still hidden.
        self._isolated = bool(plan.hidden)
        self._visibilityChanged()
        return len(visible)

    def drawBoundaryOnly(self, patches, cells) -> None:
        """DP-9083. Hide *cells*, and draw *patches* with the lines of the
        mesh. A patch that is hidden stays hidden."""
        changed = False
        for key in cells:
            item = self._items.get(key)
            if item is not None and item.isActorVisible():
                item.setActorVisible(False)
                changed = True
        for key in patches:
            item = self._items.get(key)
            if item is not None:
                item.actorInfo().setDisplayMode(DisplayMode.SURFACE_EDGE)
        if changed:
            self._visibilityChanged()

    def selectedActors(self):
        """The rows currently selected, as DisplayItems."""
        return self._displayItems(self._list.selectedItems())

    def selectedActorIds(self) -> list[str]:
        """Which actors are selected, according to the one selection model.

        Isolate and zoom used to read the rows directly, so a selection made
        in the tree or by a viewport pick reached them only if the rows had
        already been synced. Asking the service instead means every source
        of a selection drives them identically. Parts with no selection
        entity - mesh boundaries, for one - still fall back to the rows.
        """
        ids = [value for value in app.selectionService.selected_actor_ids()
               if value in self._items]
        # R26. Group headings are selectable now, and a heading has no actor
        # of its own -- it stands for the parts under it.
        rows = [item.actorInfo().id()
                for item in self._displayItems(self._list.selectedItems())]
        governed = app.selectionService.governed_actor_ids()
        return list(dict.fromkeys(
            ids + [value for value in rows if value not in governed]))

    def actorInfosFor(self, ids) -> list:
        """The ActorInfo for each id this control actually holds."""
        return [self._items[value].actorInfo()
                for value in ids if value in self._items]

    def visibilitySummary(self) -> tuple[int, int]:
        """(shown, total) -- what the "3 of 11 parts shown" chip reports."""
        keys = countedPartIds(self._items)
        shown = sum(1 for key in keys
                    if self._items[key].actorInfo().isVisible())
        return shown, len(keys)

    def isIsolated(self) -> bool:
        return self._isolated

    def _visibilityChanged(self):
        self.visibilityChanged.emit(*self.visibilitySummary())
        self.followShownParts()
        self._view.refresh()

    def followShownParts(self):
        """DP-8736. The cut faces of the section go and come with the parts."""
        follow = getattr(self._cutTool, 'shownPartsChanged', None)
        if follow is not None:
            follow()

    def refreshTransparency(self):
        """Re-decide depth peeling after a caller changed an actor's opacity.

        DP-818. Fading the geometry while a region seed is placed sets the
        same per-actor opacity this control does, and needs the same answer.
        """
        self._updateTransparency()

    def _updateTransparency(self):
        """Turn depth peeling on exactly while something translucent is drawn.

        Per-actor opacity has always been offered with no order-independent
        transparency behind it, so two overlapping translucent patches rendered
        in whatever order their props happened to sit in and the control was
        lying about what it showed. Peeling and multisampling are mutually
        exclusive on this backend, so the trade is made only when it is needed.
        """
        from foammesh.rendering import actor_info

        # Plan 48 OP. What is drawn, not what the part asked for: the route's
        # Surface opacity multiplies in, and the Gmsh model's surfaces count.
        def drawnOpacity(info):
            drawn = getattr(info, 'effectiveOpacity', None)
            return (drawn() if callable(drawn)
                    else (info.properties().opacity or 1.0))

        translucent = actor_info.externalTranslucent() or any(
            drawnOpacity(item.actorInfo()) < 1.0
            and item.actorInfo().isVisible()
            for item in self._items.values())
        setter = getattr(self._view, 'setOrderIndependentTransparency', None)
        if setter is not None:
            setter(translucent)

    def _applyCutOption(self, enabled):
        self._cutItems(self._selectedItems, enabled)

    def setPartsCut(self, keys, enabled) -> bool:
        """DP-9559. *No cut* of the menu, for these parts. False without a
        section."""
        return self._cutItems([self._items[str(key)] for key in keys],
                              enabled)

    def _cutItems(self, items, enabled) -> bool:
        option = self._cutTool.option()
        if option is None:
            return False
        cutType, planes = option
        if cutType == CutType.CLIP:
            for item in items:
                item.setCutEnabled(enabled)
                item.actorInfo().clip(planes)
        else:
            for item in items:
                item.setCutEnabled(enabled)
                item.actorInfo().slice(planes)

        self.followShownParts()
        self._view.refresh()
        return True

    def _displayWireframe(self):
        for item in self._selectedItems:
            item.actorInfo().setDisplayMode(DisplayMode.WIREFRAME)

        self._view.refresh()

    def _displaySurface(self):
        for item in self._selectedItems:
            item.actorInfo().setDisplayMode(DisplayMode.SURFACE)

        self._view.refresh()

    def _displayWireSurfaceWithEdges(self):
        for item in self._selectedItems:
            item.actorInfo().setDisplayMode(DisplayMode.SURFACE_EDGE)

        self._view.refresh()

    def _applyOpacity(self, opacity):
        for item in self._selectedItems:
            item.actorInfo().setOpacity(opacity)

        self._updateTransparency()
        self._view.refresh()

    def _applyColor(self, color):
        for item in self._selectedItems:
            item.setActorColor(color)

        # The colour was written into the actor and nothing asked the window
        # to draw again, so the part kept its old colour until some unrelated
        # interaction happened to trigger a render.
        self.refreshView()
        self.partsChanged.emit()

    def _actorPicked(self, actor, ctrlKeyPressed=False, shiftKeyPressed=False,
                     forContextMenu=False):
        if not ctrlKeyPressed and not forContextMenu:
            self._list.clearSelection()

        if not actor:
            return

        actorInfoId: str = actor.GetObjectName()
        if actorInfoId not in self._items:
            return

        if shiftKeyPressed and not forContextMenu:
            # Shift asks for the volume this face belongs to. The service
            # owns that decision, and its renderer callback selects the rows
            # back here, so the answer is the same from every source.
            if not app.selectionService.viewport_picked(
                    [actorInfoId], expand='volume'):
                self._selectAllAround(actorInfoId)          # DP-9175
            return

        item = self._items[actorInfoId]
        if not item.isSelected() and forContextMenu:
            self._list.clearSelection()

        if ctrlKeyPressed:
            item.setSelected(not item.isSelected())
        else:
            item.setSelected(True)

    def _selectAllAround(self, picked) -> None:
        """DP-9175. A mesh has no geometry volume: Shift+click takes every
        surface of the region the picked one belongs to."""
        manager = getattr(app.window, 'meshManager', None)
        regions = getattr(manager, 'regions', None)
        groups = regions().values() if callable(regions) else ()
        def kind_of(item):
            return getattr(item.actorInfo(), 'type', lambda: None)()

        kind = kind_of(self._items[picked])
        keys = next((group for group in (list(map(str, g)) for g in groups)
                     if picked in group), list(self._items))
        for key in keys:
            item = self._items.get(key)
            if item is not None and kind_of(item) == kind:
                item.setSelected(True)

    def _actorSourceUpdated(self, id_):
        option = self._cutTool.option()
        if option is None:
            return
        cutType, planes = option
        if cutType == CutType.CLIP:
            self._items[id_].actorInfo().clip(planes)
        else:
            self._items[id_].actorInfo().slice(planes)
