#!/usr/bin/env python
# -*- coding: utf-8 -*-

import asyncio
import logging

import qasync
import shiboken6

from PySide6.QtGui import QAction
from PySide6.QtWidgets import (QHBoxLayout, QHeaderView, QLabel,
                               QMessageBox, QMenu, QPushButton, QSizePolicy,
                               QSpacerItem, QWidget)
from PySide6.QtCore import QEvent, QObject, Signal

from foammesh.app import app
from foammesh.view.outside_task import modal
from foammesh.core.quantities import count_text
from foammesh.db.configurations_schema import CFDType, Shape, GeometryType
from foammesh.support.weak_slot import weak_slot
from foammesh.view.step_page import StepPage
from widgets.async_message_box import AsyncMessageBox
from .geometry import RESERVED_NAMES
from .geometry_add_dialog import GeometryAddDialog
from .geometry_import_dialog import ImportDialog, parseFeatureAngle
from .geometry_list import GeometryList, isFarfield
from .split_dialog import SplitDialog
from .stl_utility import StlImporter
from .surface_dialog import SurfaceDialog
from .volume_dialog import VolumeDialog
from foammesh.view.configuration_read import configuration_view
from widgets import async_message_box as messages
from widgets.async_dialog import popupMenu


class ContextMenu(QMenu):
    editActionTriggered = Signal()
    removeActionTriggered = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)

        self._removeAction = QAction(self.tr('Remove'), self)

        editAction = QAction(self.tr('View/edit'), self)

        self.addAction(editAction)
        self.addAction(self._removeAction)

        editAction.triggered.connect(self.editActionTriggered)
        self._removeAction.triggered.connect(self.removeActionTriggered)

        self._boundaryActions = []

    def setBoundaryActions(self, actions):
        """Put the four boundary operations on the list's own menu.

        DP-B1. They were the buttons of a second table of the same rows. The
        same `QAction` objects are on the row under the list and here, so a
        right-click and a button press are one operation on one selection
        rather than two editors of the same boundaries.
        """
        if self._boundaryActions:
            return
        self.addSeparator()
        for action in actions:
            self.addAction(action)
        self._boundaryActions = list(actions)

    def enableEditActions(self):
        self._removeAction.setVisible(True)

    def disableEditActions(self):
        self._removeAction.setVisible(False)


def _volumesFromBodies(entry, pieces):
    """One volume per CAD body, from the records the import already wrote.

    DP-419. `identifyVolumes` composes a volume out of surfaces that close,
    and for a store-written artifact every patch is its own solid, so a
    multi-body STEP gives it ten open faces and it hands all ten back loose.
    MEASURED on `coaxial_ducts`: ten surface rows, every one `volume: None`,
    against the two volume rows the same model's STL gets. So the Gmsh branch
    has no volume to type a CellZone on and no name to give a cell zone, and
    published `Part_1_solid_1_11ff99c5` where snappy published
    `coaxial_ducts_core` -- two stores, and only one of them reachable from
    the tree.

    Nothing has to be inferred to fix that. The CAD kernel already said which
    faces bound which body and the store wrote it down, one region record per
    body, and this reads it. Only where it reads cleanly: two or more bodies,
    every face claimed by exactly one of them, and every body claiming at
    least one face. Anything else is left to `identifyVolumes`, which is what
    happens for every single-body import and every STL.
    """
    records = [item for item in (entry.get('regions') or ())
               if isinstance(item, dict) and item.get('region_uuid')]
    if len(records) < 2:
        return None
    owner = {}
    for record in records:
        for value in record.get('boundary_patch_uuids') or ():
            token = str(value or '').strip()
            if not token or token in owner:
                # A face two bodies both claim is a shared boundary the tree
                # cannot show under one parent. Leave it alone rather than
                # pick one.
                return None
            owner[token] = record
    grouped = {}
    for piece in pieces:
        record = owner.get(str(getattr(piece, 'patchUuid', '') or ''))
        if record is None:
            return None
        grouped.setdefault(record['region_uuid'], []).append(piece)
    if len(grouped) != len(records):
        return None

    volumes = []
    for record in records:
        members = grouped[record['region_uuid']]
        name = str(record.get('name') or '').strip()
        for piece in members:
            piece.regionUuid = str(record['region_uuid'])
            if name:
                piece.volumeName = name
        volumes.append(members)
    return volumes


def _volumeName(surfaces):
    """What to call the assembly a set of imported surfaces forms.

    R72/R126. The old rule took the FIRST solid's name. MEASURED importing
    `venturi.stl` (solids `inlet`, `outlet`, `wall_converging`,
    `wall_diverging`): the volume arrived called **inlet**, colliding with its
    own inlet surface, which was then silently renamed `inlet_surface`; the
    name `venturi` was used nowhere. `annulus.stl` did the same. A single-solid
    file still takes its solid's name, which is what made `tee.stl` correct.
    """
    explicit = getattr(surfaces[0], 'volumeName', None)
    if explicit:
        return explicit

    solids = {getattr(surface, 'sName', '') or '' for surface in surfaces}
    solids.discard('')
    if len(solids) == 1:
        # One solid, or several that agree: its name IS the assembly's name.
        return solids.pop()

    # Several differently named solids are parts of the file, not the file.
    return surfaces[0].fName


def _composeEntry(importer, entry, stem):
    """Read one store entry back as the volumes and surfaces the tree shows.

    Returns ``(volumes, surfaces)`` the way ``StlImporter.identifyVolumes``
    does. Filter work on plain polydata, safe on a worker thread (DP-2709).
    """
    from pathlib import Path

    names, uuids = _patchIdentities(entry)
    pieces = importer.loadNamedSolids(
        Path(entry['artifact']), names, fileName=stem,
        volumeName=entry.get('name') or stem,
        geometryId=entry.get('geometry_id'), uuids=uuids)
    # DP-419. The bodies the import recorded, where it recorded more than one;
    # otherwise the composition that has always run.
    bodies = _volumesFromBodies(entry, pieces)
    if bodies is None:
        return importer.identifyVolumes()
    return bodies, []


def _patchIdentities(entry) -> tuple[dict, dict]:
    """``(solid -> patch name, patch name -> patch uuid)`` for one import.

    DP-636. A multi-solid or CAD import lists its boundaries under
    ``patches``; a single-solid STL does not -- its one boundary is the entry
    itself, with the uuid and the written solid name on the entry. Reading
    only ``patches`` left that surface's tree row without a ``patchUuid``, so
    a rename in the edit dialog could not find the manifest row (the tree
    called it ``pipe_surface``, the manifest ``pipe``) and renamed the tree
    alone: MEASURED on the 15 September guided walk, which renamed pipe.stl's
    surface ``pipe_wall1`` and exported the snappy boundary as ``pipe``.
    """
    names, uuids = {}, {}
    rows = list(entry.get('patches') or ())
    for row in rows:
        reference = row.get('source_ref') or {}
        written = reference.get('original_name')
        if written and row.get('name'):
            names[written] = row['name']
        if row.get('name') and row.get('patch_uuid'):
            uuids[row['name']] = row['patch_uuid']
    if not rows and entry.get('patch_uuid'):
        written = (entry.get('source_ref') or {}).get('original_name')
        for name in {written, entry.get('name')} - {None, ''}:
            uuids[str(name)] = entry['patch_uuid']
    return names, uuids


def _toMetres(volumes, surfaces, unit):
    """Rescale imported surfaces from the declared unit into metres.

    A ``StlSurface`` is a named polydata, so conversion replaces the polydata
    and carries every other field across -- the names are what the boundary
    patches are built from and must survive untouched.
    """
    from foammesh.core.geometry.units import si_factor, to_metres

    from .stl_utility import StlSurface

    try:
        if not unit or si_factor(unit) == 1.0:
            return volumes, surfaces
    except (KeyError, ValueError):
        return volumes, surfaces

    def convert(surface):
        return StlSurface(to_metres(surface.polyData, unit), surface.fName,
                          surface.sName, surface.sIndex)

    return ([[convert(surface) for surface in volume] for volume in volumes],
            [convert(surface) for surface in surfaces])


class _LeftPageWatcher(QObject):
    """Calls ``left`` when the watched page widget is hidden by a route.

    Every way off the Geometry step -- a numbered step, a branch task, the
    scene page -- swaps the content stack, which hides this page's widget. Only
    the numbered route also calls ``GeometryPage.hide``, so the widget is the
    one place that sees them all. A window that is merely hidden or closed
    hides its children without ``isHidden()`` becoming true on them.
    """

    def __init__(self, widget, left):
        super().__init__(widget)
        self._widget = widget
        self._left = left
        widget.installEventFilter(self)

    def eventFilter(self, obj, event):
        # When the cyclic collector frees an orphaned page, it can clear this
        # watcher's attributes before Qt destroys the widget. The widget's
        # Hide during that teardown then arrives with no `_widget` set.
        # PySide6 6.11 on Python 3.14 delivers it; nothing is left to act on.
        widget = getattr(self, '_widget', None)
        if (widget is not None and obj is widget
                and event.type() == QEvent.Type.Hide
                and not event.spontaneous() and widget.isHidden()):
            self._left()
        return False


def _stepManager():
    return getattr(getattr(app, 'window', None), '_stepManager', None)


def _taskTitle(task_id: str) -> str:
    """The step name a task id is shown by (``snappy.domain_regions`` ->
    Domain & regions), falling back to the id."""
    try:
        from foammesh.core.engine.registry import ENGINE_REGISTRY
        engine = str(task_id).split('.', 1)[0]
        return ENGINE_REGISTRY.get(engine).workflow_descriptor().task(
            task_id).title
    except Exception:                                        # noqa: BLE001
        return str(task_id)


class GeometryPage(StepPage):
    geometryRemoved = Signal()

    def __init__(self, ui):
        super().__init__(ui, ui.geometryPage)

        self._geometryManager = None
        #: Geometry ids being adopted from the store (DP-2730), so a second
        #: event during the compose does not write the same rows twice.
        self._adopting = set()
        self._list = GeometryList(self._ui.geometryList)
        self._menu = None

        self._dialog = None
        self._menu = ContextMenu()
        self._actorsBackup = []
        #: True while the tree is being written from the selection
        #: snapshot, so that echo is not read back as a user action.
        self._selectionEcho = False
        self._interfacePairs = None
        self._interfacePairsFolder = None
        #: DP-6678. The pairs the section held when its fold was last set.
        self._pairRowsSeen = 0
        self._boundaries = None
        self._cad = None
        self._tessReadout = None
        self._cadFolder = None
        self._lockBanner = None
        #: The column of secondary actions under Import / Add (DP-7025).
        self._toolLinks = None
        #: Plan 42 SG22 (Q1): Geometry > Convert CAD to surface.
        self._convertCad = None
        #: Plan 42 SG21 (D6): Geometry > Construct...
        self._constructButton = None
        self._constructDialog = None
        #: Plan 37: Geometry > Farfield... -- the entry, its open dialog, the
        #: row menu and what it draws in the viewport.
        self._farfieldButton = None
        self._farfieldDialog = None
        self._farfieldMenu = None
        self._farfieldActors = ()
        #: DP-1183. One line under the tree: how big the whole model is.
        self._modelSize = None
        #: Plan 54 W4: Geometry > Rotating or porous zone…
        self._zoneButton = None
        self._zoneSheet = None
        self._setupButton = None
        self._setupSheet = None
        self._setupActor = None
        #: Plan 54 W3: Geometry > Add periodic pair… (Gmsh).
        self._periodicButton = None
        #: Plan 54 W2: the Gmsh picking section, and whether the page
        #: follows the mesher yet.
        self._gmshSection = None
        self._followsMesher = False

        #: VA1. True while this page has put a drawn mesh out of sight to
        #: show the geometry, so leaving the page can draw it again.
        self._meshPutAside = False
        self._meshRestore = None
        _LeftPageWatcher(self._widget, self._pageLeft)   # parented to the widget

        self._mountListEmptyState()
        self._connectSignalsSlots()

    def isNextStepAvailable(self):
        return configuration_view(app.facadeClient).elementCount('geometry') > 0

    def _pageLeft(self) -> None:
        """VA1. Draw again the mesh this page put aside.

        MEASURED on a reopened, meshed Gmsh case: 8 drawn objects on open and
        0 after steps 1, 2, 5 and 11, because showing Geometry unloaded the
        mesh and nothing that came after asked for it again.
        """
        if not self._meshPutAside:
            return
        self._meshPutAside = False
        window = getattr(app, 'window', None)
        draw = getattr(window, 'drawStoredResult', None)
        if draw is None:
            return
        try:
            self._meshRestore = asyncio.ensure_future(draw())
        except RuntimeError:                        # no running event loop
            self._meshRestore = None

    async def show(self, isWorkingStep: bool, batchRunning: bool):
        if not self._loaded:
            self.load()
        else:
            # Another page may have changed what the case holds since this one
            # was last on screen: the Repair page cuts one surface into five
            # boundaries, and those are database rows now (R169). The tree is
            # written from the database rather than kept in step with it, so
            # coming back here has to read it again -- otherwise the page that
            # names the boundaries shows the surface they replaced.
            self._list.load()
            self._ensureBoundaryActions()
            self._ensureCadPanel()
            self._updateNextStepAvailable()
        self._ensureFarfieldButton()
        self._updatePeriodicEntry()

        restore, self._meshRestore = self._meshRestore, None
        if restore is not None:
            restore.cancel()
        meshes = app.window.meshManager
        putAside = bool(getattr(meshes, 'isEmpty', lambda: True)() is False)
        meshes.unload()
        if putAside:
            # A drawn mesh hides the geometry it was made from, so putting
            # the mesh away has to bring the geometry back, or the viewport
            # is empty (VA1).
            self._meshPutAside = True
            geometry = getattr(app.window, 'geometryManager', None)
            if geometry is not None:
                geometry.show()
        self._showFarfieldOverlay(True)

    async def hide(self):
        self._showFarfieldOverlay(False)
        if self._setupSheet is not None:
            # Its surfaces are picked on this page.
            self._setupSheet.reject()
        return True

    def load(self):
        self._geometryManager = app.window.geometryManager
        self._list.load()
        self._ensureLockBanner()
        self._ensureBoundaryActions()
        self._ensureCadPanel()
        self._ensureInterfacePairPanel()
        self._ensureFarfieldButton()
        self._ensureConstructButton()
        self._ensureZoneButton()
        self._ensureSetupButton()
        self._ensurePeriodicButton()
        self._ensureModelSize()
        self._ensureGmshSection()
        self._followMesher()

        # Whatever selected the geometry - a viewport pick, the display
        # control, an operation - the tree shows it.
        #
        # DP-389. There used to be a second path here: the geometry manager's
        # `selectedActorsChanged` was wired straight into the tree. That
        # signal carries *actor* ids, and a closed volume is one entity over
        # the actors of its children, so applying a volume selection to the
        # renderer made the display control echo the child surfaces and this
        # page wrote them into the tree. MEASURED live: selecting the volume
        # row of `jacketed_pipe_fluid` (id 1) left the tree holding id 2, its
        # one boundary surface -- so `_openEditDialog` never saw a volume and
        # `VolumeDialog`, the only place CellZone is offered, could not be
        # opened at all. The manager already hands that same signal to
        # `SelectionService.viewport_picked`, which ignores an echo raised
        # while the service is applying to the renderer; the tree follows
        # `selection_changed`, which carries stable ids. One path, one answer.
        service = app.selectionService
        try:
            service.selection_changed.disconnect(self._mirrorSelection)
        except (KeyError, LookupError, RuntimeError, TypeError, ValueError):
            pass
        service.selection_changed.connect(self._mirrorSelection)

        self._loaded = True

    def _ensureModelSize(self):
        """Mount the line that says how big the whole model is (DP-1183)."""
        if self._modelSize is None:
            layout = self._widget.layout()
            if layout is None:
                return
            label = QLabel(self._widget)
            label.setObjectName('geometryModelSize')
            label.setWordWrap(True)
            # Under the list's own action row, which DP-511 keeps directly
            # under the list.
            index = layout.indexOf(self._ui.geometryList)
            boundaries = self._boundaries
            if boundaries is not None and layout.indexOf(boundaries) > -1:
                index = layout.indexOf(boundaries)
            layout.insertWidget(index + 1 if index > -1 else layout.count(),
                                label)
            self._modelSize = label
        self._updateModelSize()

    def modelSizeText(self) -> str:
        """"Model size: 300 × 50 × 50 mm, diagonal 308.2 mm", or ''.

        DP-1183. The page that holds the model never said how big it was:
        a surface's own X/Y/Z range was two dialogs away, and the extent
        readout left the viewport toolbar with DP-811. The box is every
        surface the case holds, read from the actors the viewport draws,
        so it moves with every import and removal.
        """
        from foammesh.core.geometry.measure import format_size

        manager = self._geometryManager or getattr(
            getattr(app, 'window', None), 'geometryManager', None)
        surfaces = getattr(manager, 'getSurfaceBounds', None)
        try:
            extent = surfaces() if surfaces is not None else None
            size = format_size(extent.toTuple()) if extent is not None else ''
        except Exception:                                    # noqa: BLE001
            size = ''
        return self.tr('Model size: {0}').format(size) if size else ''

    def _updateModelSize(self):
        if self._modelSize is None:
            return
        text = self.modelSizeText()
        self._modelSize.setText(text)
        self._modelSize.setVisible(bool(text))

    def _updateNextStepAvailable(self):
        # Every import, removal and reload of the tree passes through here,
        # which is every change to what the model is.
        super()._updateNextStepAvailable()
        self._updateModelSize()

    def _selectedGeometryIds(self):
        """The geometry rows the tree has selected, in the order they read.

        Visual order, not selection order: a merge names the boundary after
        the first of them, and `selectedItems()` hands them back in whatever
        order the selection model happened to grow.
        """
        tree = self._ui.geometryList
        found = []

        def walk(item):
            if isFarfield(item):
                return
            if item.isSelected():
                found.append(str(item.gId()))
            for index in range(item.childCount()):
                walk(item.child(index))

        if not hasattr(tree, 'topLevelItemCount'):
            return found
        for index in range(tree.topLevelItemCount()):
            walk(tree.topLevelItem(index))
        return found

    def _ensureBoundaryActions(self):
        """Put the four boundary operations on the list itself (DP-B1).

        R178 moved the controls that rename, merge and split boundaries here
        from 2. Repair, and they arrived as a panel with a table of its own.
        That left the page holding two lists of the same seven boundaries --
        the tree, which showed them, and the table, which edited them -- so
        the row the user was reading was never the row the user could edit.
        The table is gone; the operations act on the tree's selection, from a
        row under it and from its context menu.
        """
        if self._boundaries is not None:
            self._boundaries.refresh()
            return
        layout = self._widget.layout()
        if layout is None:
            # Isolated widget tests do not build the generated page.
            return
        from .boundary_panel import BoundaryActions

        self._boundaries = BoundaryActions(self._selectedGeometryIds,
                                           self._widget)
        # A split writes new rows into the tree, so the tree has to be read
        # again -- otherwise the page that names the boundaries goes on
        # showing the surface they replaced.
        self._boundaries.geometryChanged.connect(self._reloadFromDatabase)
        index = layout.indexOf(self._ui.geometryList)
        if index < 0:
            self._addRow(layout, self._boundaries)
        else:
            # DP-7025. The line for an empty list belongs to the list.
            empty = layout.indexOf(self._listEmpty) if self._listEmpty else -1
            layout.insertWidget(max(index, empty) + 1, self._boundaries)
        self._menu.setBoundaryActions(self._boundaries.boundaryActions())
        # DP-6094. Split by angle is offered while the selection is one body.
        self._ui.geometryList.itemSelectionChanged.connect(
            self._boundaries.selectionChanged)
        self._boundaries.setLocked(not self._ui.geometryButtons.isEnabled())
        self._boundaries.refresh()

    def _ensureLockBanner(self):
        """Say the step is locked, and offer the way out of it (DP-B3).

        A locked page went flat -- every control disabled -- and said nothing
        about why. The only sentence that mentioned unlocking came from a
        double-click and named `Unlock`, which is a footer button that is not
        on this page at all. The banner is the page saying what state it is
        in.

        Plan 54 W2. The banner had an "Edit geometry…" button, named like the
        Gmsh step that is merged away. The padlock on the step's tab unlocks
        (DP-6729), and the banner says so; the button is gone.
        """
        if self._lockBanner is not None:
            return
        layout = self._widget.layout()
        if layout is None:
            return
        banner = QWidget(self._widget)
        banner.setObjectName('geometryLockBanner')
        row = QHBoxLayout(banner)
        row.setContentsMargins(0, 0, 0, 0)
        indicator = QLabel(self.tr('Locked'), banner)
        indicator.setObjectName('geometryLockedIndicator')
        # DP-6730. Which step holds the geometry, and what unlocking does.
        reason = QLabel(banner)
        reason.setObjectName('geometryLockedReason')
        reason.setWordWrap(True)
        row.addWidget(indicator)
        row.addWidget(reason, 1)
        index = layout.indexOf(self._ui.geometryList)
        layout.insertWidget(index if index > -1 else 0, banner)
        self._lockBanner = banner
        banner.setVisible(bool(self._locked))

    def _discardedResults(self):
        """What unlocking this step throws away, read out of the case.

        Named rather than summarised: `unlocking discards everything meshed
        from it` is as true of a case with no mesh, no quality report and no
        export as of one with all three, and a warning that is true of
        nothing is one the user learns to click through.
        """
        names = [self.tr('the prepared geometry')]
        path = getattr(getattr(app, 'project', None), 'path', None)
        if path is None:
            return names
        if self._hasMesh(path):
            names.append(self.tr('the mesh'))
        if self._hasQualityReport(path):
            names.append(self.tr('the mesh quality report'))
        if self._hasExportRecord(path):
            names.append(self.tr('the export record'))
        return names

    @staticmethod
    def _hasMesh(path):
        from foammesh.core.facade.mesh_presence import has_engine_mesh

        # SG22: asked without an engine, which has_engine_mesh answers both
        # ways (a polyMesh, or a native Gmsh artifact), so this page reads
        # no engine.
        try:
            return bool(has_engine_mesh(path, ''))
        except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
            return False

    @staticmethod
    def _hasQualityReport(path):
        from foammesh.core.quality import checkmesh_service

        try:
            return checkmesh_service.report_path(path).exists()
        except (OSError, TypeError, ValueError):
            return False

    @staticmethod
    def _hasExportRecord(path):
        from foammesh.core.case import ArtifactHistoryStore
        from foammesh.core.import_export.authored import export_record

        try:
            entries = [entry.to_dict()
                       for entry in ArtifactHistoryStore(path).entries()]
            return bool(export_record(entries))
        except (AttributeError, KeyError, OSError, RuntimeError, TypeError,
                ValueError):
            return False

    def _editLockedGeometry(self):
        """Unlock the step from one of this page's read-only editors.

        DP-6114. Since Plan 43 LY9 Proceed locks Geometry in the case
        (``setup.geometry``), and the footer's unlock only cleared the
        legacy pages: Yes discarded the prepared geometry and left the step
        locked, refusing the edit it had just offered. A step the case holds
        locked is unlocked by the banner link's route, which asks once,
        naming what goes, and releases the lock.
        """
        manager = _stepManager()
        # DP-6730. The lock may be a later step's (Domain & regions on
        # snappyHexMesh, Describe geometry on Gmsh): that step is unlocked.
        held = getattr(manager, 'geometryLockTask', None)
        task = held() if callable(held) else None
        if task:
            request = getattr(manager, 'requestTaskUnlock', None)
            if callable(request) and request(task):
                return
        request = getattr(manager, 'requestStepUnlock', None)
        if callable(request) and request('setup.geometry'):
            return
        discarded = self._discardedResults()
        if len(discarded) == 1:
            what = discarded[0]
        else:
            what = self.tr('{0} and {1}').format(
                ', '.join(discarded[:-1]), discarded[-1])
        def answered(answer):
            if answer != QMessageBox.StandardButton.Yes:
                return
            # The same button the footer shows, so one route clears the later
            # steps and re-opens this one: `StepManager._unlockCurrentStep`.
            unlock = getattr(self._ui, 'unlock', None)
            if unlock is not None:
                unlock.click()

        messages.askQuestion(
            self._widget, self.tr('Unlock geometry'),
            self.tr('Unlocking the geometry discards {0}. Everything after '
                    'this step has to be made again from the changed '
                    'geometry.\n\nUnlock it anyway?').format(what),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No, then=answered)

    @staticmethod
    def _cadEntries():
        """The CAD sources the case holds, read from the artifact store.

        A manifest read, not a CAD read: it says which entries have a solid
        model and what deflection each was faceted at, without opening OCCT.
        """
        project = getattr(app, 'project', None)
        if project is None or getattr(project, 'path', None) is None:
            return []
        try:
            from foammesh.core.geometry import GeometryArtifactStore
            entries = GeometryArtifactStore(project.path).entries()
        except (OSError, ValueError):
            return []
        return [entry for entry in entries if entry.get('cad_artifact')]

    def _ensureCadPanel(self):
        """Mount the CAD tessellation controls, for cases that have CAD (F-10).

        The deflection decides whether the facets the mesher sees are the part
        or a caricature of it, and until now it was a constant inside the
        importer: the panel that sets it was built, tested and never mounted
        anywhere, so a STEP file was always faceted at 0.1 whatever its size.
        The panel shows only when the case holds a solid model -- an STL is
        already faceted and has nothing to re-tessellate.

        Plan 54 R2. And only off Gmsh: snappyHexMesh meshes the facets, so
        the deflection is its question; Gmsh meshes the CAD itself and reads
        no facets, so the section is not there on a Gmsh case.
        """
        entries = self._cadEntries()
        self._ensureConvertCadButton(entries)
        if self._cad is None:
            layout = self._widget.layout()
            if layout is None:
                # Isolated widget tests do not build the generated page.
                return
            from foammesh.view.widgets.folder_header import FolderHeader

            from .cad_page import CadPanel

            # DP-6104 (user, 2026-10-31). CAD tessellation was the one thing
            # inside an Advanced fold, so a CAD case opened two folds to
            # reach one form; it is mounted on the page, folded. GEO-04: it
            # is a setting a case touches once, so it opens shut (Plan 33
            # section 1.1), and DP-6091: it shows only with a solid model.
            self._cadFolder = FolderHeader(self.tr('CAD tessellation'),
                                           self._widget)
            self._cadFolder.setObjectName('geometryCadFolder')
            self._cadFolder.setChecked(False)
            self._cad = CadPanel(self._widget)
            self._cad.setObjectName('geometryCadPanel')
            self._cad.retessellateRequested.connect(self._retessellateCad)
            self._addRow(layout, self._cadFolder)
            self._addRow(layout, self._cad)
            self._cadFolder.setContents(self._cad)
            # Plan 54 T2/T3: what the facets are against the cells.
            from foammesh.view.geometry.tessellation_readout import (
                TessellationReadout)
            self._tessReadout = TessellationReadout(self._widget)
            self._tessReadout.setObjectName('geometryCadTessellationReadout')
            self._tessReadout.retessellateRequested.connect(
                self._retessellateToMatch)
            # Plan 54 T4: a body's own deflection.
            self._tessReadout.overrideRequested.connect(
                self._setBodyDeflection)
            self._tessReadout.overrideCleared.connect(
                self._clearBodyDeflection)
            self._addRow(layout, self._tessReadout)
        self._cad.setStoreEntries(entries)
        # The case says whether there is anything to re-facet; the fold says
        # whether the user has asked to see it.
        shown = bool(entries) and not self._onGmsh()
        self._cadFolder.setVisible(shown)
        self._cad.setVisible(shown and self._cadFolder.isChecked())
        if self._tessReadout is not None:
            self._tessReadout.setVisible(shown)
            self._refreshTessReadout()

    @staticmethod
    def _onGmsh() -> bool:
        """Whether the case is meshed by Gmsh (Plan 54 R2)."""
        from foammesh.view.engine_context import (
            WHEN_GMSH, configured_engine, engine_holds)
        try:
            return engine_holds(configured_engine(), *WHEN_GMSH)
        except Exception:                                    # noqa: BLE001
            return False

    def _followMesher(self) -> None:
        """Plan 54 R2. Re-read what the page shows when the mesher changes."""
        if self._followsMesher:
            return
        from foammesh.view.engine_context import engine_context
        try:
            engine_context().engineChanged.connect(self._mesherChanged)
        except Exception:                                    # noqa: BLE001
            return
        self._followsMesher = True

    def _mesherChanged(self, *_args) -> None:
        if not self._loaded or not shiboken6.isValid(self._widget):
            return
        self._ensureCadPanel()
        self._updateConstructEntry()
        self._updatePeriodicEntry()

    def _cadTessellation(self):
        """What the panel says a CAD import should be faceted at, if mounted."""
        if self._cad is None:
            return None
        import dataclasses

        # Plan 54 T1 (DP-6853): each file's own size decides the linear
        # deflection unless a person typed one.
        return dataclasses.asdict(self._cad.importParams())

    @qasync.asyncSlot(object)
    async def _retessellateCad(self, params):
        """Re-facet the CAD in the case at the deflection now on the panel.

        A new revision of the same geometry rather than a re-import: the
        boundaries keep their names and the patch map is carried across, which
        is what makes changing the deflection safe once a case has been named.
        """
        import dataclasses

        from foammesh.core.facade.errors import FacadeError

        # Plan 54 T4. A body with its own deflection keeps it: the panel's
        # deflection is for the bodies that have none.
        from foammesh.core.geometry.store import tessellation_override
        ids = [entry['geometry_id'] for entry in self._cadEntries()
               if tessellation_override(entry) is None]
        if not ids:
            return
        settings = dataclasses.asdict(params)
        try:
            for geometryId in ids:
                await app.facadeClient.run('geometry.repair.apply', {
                    'route': 'cad', 'geometry_id': geometryId,
                    'actions': [{'action': 'cad.retessellate',
                                 'params': settings}]})
        except (RuntimeError, OSError, ValueError, FacadeError) as ex:
            await modal(
                messages.warning,
                self._widget, self.tr('Re-tessellate'), str(ex))
            return
        self._ensureCadPanel()         # reads the readout again as well
        self._reloadFromDatabase()

    @qasync.asyncSlot()
    async def _refreshTessReadout(self):
        """Plan 54 T2: read what the facets are against the cells."""
        from foammesh.core.facade.errors import FacadeError

        if self._tessReadout is None:
            return
        # A passive read fired from every panel refresh (lock, unlock,
        # reload): it must never raise into the event loop. With no case
        # open there is no client (or one without `run`), as
        # StepManager._lockStep already allows for; a read that fails
        # leaves the readout as it was.
        runner = getattr(app.facadeClient, 'run', None)
        if runner is None:
            return
        try:
            answer = await runner('geometry.cad.tessellation_readout', {})
        except (RuntimeError, OSError, ValueError, FacadeError):
            return
        if shiboken6.isValid(self._tessReadout):
            self._tessReadout.setReadout(answer.payload)

    @qasync.asyncSlot(list)
    async def _retessellateToMatch(self, ids):
        """Plan 54 T3: re-facet the sources the readout says are coarse."""
        from foammesh.core.facade.errors import FacadeError

        try:
            answer = await app.facadeClient.run(
                'geometry.cad.retessellate', {'geometry_ids': list(ids)})
        except (RuntimeError, OSError, ValueError, FacadeError) as ex:
            await modal(
                messages.warning,
                self._widget, self.tr('Re-tessellate'), str(ex))
            return
        if self._tessReadout is not None:
            self._tessReadout.setReadout((answer.payload or {}).get('readout'))
        self._ensureCadPanel()
        self._reloadFromDatabase()

    @qasync.asyncSlot(str, float, float)
    async def _setBodyDeflection(self, geometryId, linear, angular):
        """Plan 54 T4: give one body its own deflection and re-facet it."""
        await self._runBodyDeflection({
            'geometry_id': str(geometryId),
            'linear_deflection': float(linear),
            'angular_deflection_deg': float(angular)})

    @qasync.asyncSlot(str)
    async def _clearBodyDeflection(self, geometryId):
        """Plan 54 T4: drop a body's own deflection.

        The body goes back to what the CAD tessellation box says: its
        linear deflection where a person typed one, else the part's size.
        """
        parameters = {'geometry_id': str(geometryId), 'clear': True}
        if self._cad is not None:
            params = self._cad.importParams()
            if params.linear_deflection is not None and not params.relative:
                parameters['linear_deflection'] = float(
                    params.linear_deflection)
            parameters['angular_deflection_deg'] = float(
                params.angular_deflection_deg)
        await self._runBodyDeflection(parameters)

    async def _runBodyDeflection(self, parameters):
        from foammesh.core.facade.errors import FacadeError

        try:
            answer = await app.facadeClient.run(
                'geometry.cad.tessellation_override', parameters)
        except (RuntimeError, OSError, ValueError, FacadeError) as ex:
            await modal(
                messages.warning,
                self._widget, self.tr('Body deflection'), str(ex))
            return
        if self._tessReadout is not None:
            self._tessReadout.setReadout((answer.payload or {}).get('readout'))
        self._ensureCadPanel()
        self._reloadFromDatabase()

    def _ensureInterfacePairPanel(self):
        """Mount engine-neutral conformal/periodic/NCC pairing at geometry level.

        DP-497. The table was folded shut inside `Advanced`, a fold inside a
        fold, so a two-body case -- the one case that needs a pair -- showed
        no sign that pairs exist. It is a section of the page now, open, just
        above `Advanced`.

        DP-496 (audit MA-06). A pair joins two prepared surfaces, so it is
        authored once the geometry is prepared -- and authoring it then keeps
        the prepared geometry: the table stays live while the step is locked,
        and a pair stales the engine plan and the mesh, not the preparation.
        """
        if self._interfacePairs is not None:
            self._interfacePairs.refresh()
            self._followPairRows()
            return
        layout = self._widget.layout()
        if layout is None:
            # Small isolated widget tests do not construct the generated main
            # window layout. Production always supplies it.
            return
        from foammesh.view.widgets.folder_header import FolderHeader
        from foammesh.view.geometry.interface_pair_panel import InterfacePairPanel

        # DP-6098. "Interface pairs" read, on a CHT case, as the place the
        # region interfaces are; it holds periodic pairs only.
        self._interfacePairsFolder = FolderHeader(self.tr('Periodic pairs'),
                                                  self._widget)
        self._interfacePairsFolder.setObjectName(
            'geometryInterfacePairsFolder')
        # Three short columns. This panel lives in the navigation column, and
        # every column past these cut its heading to fragments ("er scope t",
        # "tch tolerar"); DP-497 took the transform off as well, which showed
        # as a clipped `transl...` at the product width. The table says which
        # pair this is, whether it is on and how it couples; the scopes,
        # tolerance and transform live in the editor, which has the width to
        # show them.
        # DP-556. Add opens on two faces that touch, and OK asks before
        # saving a coincident pair whose faces do not.
        # DP-6008. Periodic pairs only; a conformal or non-conformal
        # interface is the surface's Role and Partner.
        # DP-6678. A fourth short column: the pair's form (conformal or
        # non-conformal), which is what the person chooses on a pair.
        pairsTitle = self.tr('Periodic (cyclic) interface pairs')
        self._interfacePairs = InterfacePairPanel(
            app.facadeClient, 'geometry.interface_pairs', pairsTitle,
            ('name', 'enabled', 'coupling', 'form'), self._widget,
            unscoped_note=self.tr(
                'A pair joins two prepared surfaces. Prepare the geometry '
                'first, then come back here and add the pair: adding it '
                'keeps the prepared geometry.'))
        self._interfacePairs.setObjectName('geometryInterfacePairsPanel')
        # Plan 44 FIT (DP-2668). The fold header names the section; the box
        # inside said it again in 25 px. The sentence is the header's tooltip.
        self._interfacePairsFolder.setToolTip(pairsTitle)
        if hasattr(self._interfacePairs, 'setTitle'):
            self._interfacePairs.setAccessibleName(pairsTitle)
            self._interfacePairs.setTitle('')
        table = getattr(self._interfacePairs, 'table', None)
        if table is not None:
            # The name takes the spare width; the two short columns keep to
            # their contents, so neither is clipped and nothing scrolls.
            header = table.horizontalHeader()
            header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
            for column in range(1, table.columnCount()):
                header.setSectionResizeMode(
                    column, QHeaderView.ResizeMode.ResizeToContents)
        index = (layout.indexOf(self._cadFolder)
                 if self._cadFolder is not None else -1)
        if index < 0:
            self._addRow(layout, self._interfacePairsFolder)
            self._addRow(layout, self._interfacePairs)
        else:
            layout.insertWidget(index, self._interfacePairs)
            layout.insertWidget(index, self._interfacePairsFolder)
        # Plan 44 GFIT (DP-2668, user decision 2026-10-16). With no pair
        # authored the table is a secondary section whose defaults let the
        # user proceed, so it stands closed behind its header; with a pair
        # (or a two-body case that needs one) it stays open, as DP-497 asked.
        rows = (table.rowCount() if table is not None else 1)
        if rows == 0:
            self._interfacePairsFolder.setChecked(False)
        self._pairRowsSeen = rows
        changed = getattr(self._interfacePairs, 'childrenChanged', None)
        if changed is not None:
            changed.connect(self._notePairRows)
        self._interfacePairsFolder.setProperty('foammeshSectionFold', True)
        self._interfacePairsFolder.setContents(self._interfacePairs)

    def _pairRows(self) -> int:
        table = getattr(self._interfacePairs, 'table', None)
        return table.rowCount() if table is not None else 0

    def _notePairRows(self):
        """A row the person added or removed here leaves the fold as it is."""
        self._pairRowsSeen = self._pairRows()
        self._syncPeriodicStep()

    def _followPairRows(self):
        """Open the section when it comes to hold a pair; close it at none.

        DP-6678. The rule above (closed with no pair, open with one) was
        read once, when the section was made, and the section is made on
        the empty case a FoamCAD model is then loaded into. MEASURED on the
        snappy sector: the load brought the periodic pair and the section
        stayed closed, so the page showed no sign of it.

        It is read again wherever the rows are read again from the case: a
        load, an undo, a redo, a return to this page. Only a change between
        none and some moves the fold, so a section the person opened or
        closed themselves stays as they left it.
        """
        folder = self._interfacePairsFolder
        if folder is None or getattr(self._interfacePairs, 'table',
                                     None) is None:
            return
        rows = self._pairRows()
        before, self._pairRowsSeen = self._pairRowsSeen, rows
        if bool(rows) != bool(before) and folder.isChecked() != bool(rows):
            folder.setChecked(bool(rows))
        if bool(rows) != bool(before):
            self._syncPeriodicStep()

    def retranslate(self):
        self._list.retranslate()

    def _connectSignalsSlots(self):
        self._ui.geometryList.customContextMenuRequested.connect(self._executeContextMenu)
        # Double-click opens the same editor the context menu does. Everything
        # a surface has -- its CFD type, and the scale/rotate/translate widget
        # for an imported one -- lived behind a right-click nobody had been
        # told about, so a user who double-clicked a row (which is what a tree
        # of things trains you to do) got nothing at all and concluded the
        # options were gone.
        self._ui.geometryList.itemDoubleClicked.connect(self._doubleClicked)
        # DP-6644. The tree and the page die together in one reference cycle;
        # the tree's teardown still says its selection changed, and a slot on
        # a page Python has half collected raised `Slot 'GeometryPage::' not
        # found`. A weak slot does nothing once the page is gone.
        self._list.selectedItemsChanged.connect(
            weak_slot(self._selectedItemsChanged))
        self._ui.import_.clicked.connect(self._importClicked)
        self._ui.add.clicked.connect(self._addClicked)
        self._nameGeometryButtons()
        self._menu.editActionTriggered.connect(self._openEditDialog)
        self._menu.removeActionTriggered.connect(self._removeGeometry)

    def _nameGeometryButtons(self):
        """Say what each button brings in (Plan 40 UXB1, #30).

        `Import` and `Add` stood side by side and read as the same thing.
        One brings in a file, the other makes a simple shape, so each says
        which. The shortcut keys of the Designer labels are kept.
        """
        self._ui.import_.setText(self.tr('&Import file…'))
        self._ui.import_.setToolTip(self.tr(
            'Bring a CAD or mesh file into the case'))
        # DP-6103 (user, 2026-10-31). "Add shape" and Construct both said
        # they make boxes, cylinders and spheres. This one makes the shapes
        # snappyHexMesh refines or zones cells with, which a Gmsh case does
        # not read; Construct makes solids. Each is named for what it makes.
        self._ui.add.setText(self.tr('&Refinement shape…'))
        self._ui.add.setToolTip(self.tr(
            'Add a box, cylinder, sphere or plane that snappyHexMesh refines '
            'or zones cells with (a Gmsh case does not use it)'))

    def _doubleClicked(self, item, _column):
        """Open the editor for the row that was double-clicked.

        Selecting first matters: the editor reads the *selection*, and a
        double-click on an unselected row would otherwise edit whatever was
        selected before -- the quietest kind of wrong.
        """
        if not item.isSelected():
            self._ui.geometryList.setCurrentItem(item)
        if isFarfield(item):
            self._openFarfield()
            return
        if self._locked:
            # R71. The locked page used to swallow the gesture: the row still
            # highlighted and still looked editable, so the user repeated the
            # double-click and nothing ever said the geometry had been
            # prepared or that Unlock is the way back in.
            messages.warning(
                self._widget, self.tr('Geometry locked'),
                self.lockReason())
            return
        if self._list.selectedItems():
            self._openEditDialog()

    def _executeContextMenu(self, pos):
        try:
            hit = self._ui.geometryList.itemAt(pos)
        except (AttributeError, TypeError):
            hit = None
        if isFarfield(hit):
            self._ui.geometryList.setCurrentItem(hit)
            popupMenu(self._farfieldContextMenu(),
                      self._ui.geometryList.mapToGlobal(pos))
            return
        if not self._list.selectedItems():
            return

        if self._locked:
            self._menu.disableEditActions()
        else:
            self._menu.enableEditActions()

        popupMenu(self._menu, self._ui.geometryList.mapToGlobal(pos))

    def _selectedItemsChanged(self):
        """Tell the selection service what the tree now shows.

        The old code drove the geometry manager directly behind a signal
        blocker, so the service - which the display control, the overlay and
        the viewport all read - never learned that the tree had changed.
        The echo flag replaces the blocker: it stops the service's own
        callback from bouncing back into here as a fresh user selection.
        """
        if getattr(self, '_selectionEcho', False):
            return
        from foammesh.app import app
        known = {entity.stable_id for entity in app.selectionService.entities()}
        app.selectionService.select(
            [id_ for id_ in self._list.selectedIDs() if str(id_) in known])

    def _mirrorSelection(self, stable_ids):
        """Show in the tree whatever selected the geometry, from any source."""
        # DP-2103. The service outlives the pages that subscribed to it; a page
        # whose widgets are gone (its window closed) unsubscribes instead of
        # writing into a deleted tree.
        from shiboken6 import isValid
        tree = getattr(self._list, '_tree', None)
        if tree is not None and not isValid(tree):
            try:
                app.selectionService.selection_changed.disconnect(
                    self._mirrorSelection)
            except (KeyError, LookupError, RuntimeError, TypeError, ValueError):
                pass
            return
        self._selectionEcho = True
        try:
            self._list.setSelectedItems([str(value) for value in stable_ids])
        finally:
            self._selectionEcho = False

    #: Plan 44 MF20. An empty list is one line, not a 180 px blank rectangle.
    EMPTY_LIST_HEIGHT = 48

    def _mountListEmptyState(self):
        """Say "nothing here yet" in one line while the geometry list is empty."""
        tree = getattr(self._ui, 'geometryList', None)
        layout = self._widget.layout() if self._widget is not None else None
        self._listEmpty = None
        if tree is None or layout is None or layout.indexOf(tree) < 0:
            return
        label = QLabel(self.tr(
            'No geometry yet. Import a file or add a shape.'), self._widget)
        label.setObjectName('geometryListEmpty')
        # Plan 44 F4. One line of it is 272 px, more than the 259 px a
        # 1280 px window's sheet gives the page; it wraps.
        label.setWordWrap(True)
        label.setProperty('foammeshRole', 'emptyState')
        label.setAccessibleName(self.tr('Geometry list is empty'))
        layout.insertWidget(layout.indexOf(tree) + 1, label)
        self._listEmpty = label
        # DP-7025. The last thing in the page, see ``_setSlack``.
        self._slack = QSpacerItem(0, 0)
        layout.addItem(self._slack)
        self._listNormalMinimum = tree.minimumHeight()
        model = tree.model()
        for signal in (model.rowsInserted, model.rowsRemoved,
                       model.modelReset, model.layoutChanged,
                       tree.expanded, tree.collapsed):
            signal.connect(weak_slot(self._scheduleListSync))   # DP-6644
        self._syncListEmptyState()

    def _setSlack(self, taken: bool):
        """DP-7025. Let the foot of the page take its spare height, or not.

        With geometry in the list the list takes it. On an empty page no row
        wants it, and Qt shared it out as gaps between the rows.
        """
        slack = getattr(self, '_slack', None)
        if slack is None:
            return
        layout = self._widget.layout()
        slack.changeSize(
            0, 0, QSizePolicy.Policy.Minimum,
            QSizePolicy.Policy.Expanding if taken
            else QSizePolicy.Policy.Minimum)
        for index in range(layout.count()):
            if layout.itemAt(index).spacerItem() is not None:
                layout.setStretch(index, 1 if taken else 0)
        layout.invalidate()

    def _addRow(self, layout, widget):
        """Add *widget* as the last row, above the page's spare height."""
        count = layout.count()
        last = layout.itemAt(count - 1) if count else None
        if last is not None and last.spacerItem() is not None:
            layout.insertWidget(count - 1, widget)
        else:
            layout.addWidget(widget)

    def _scheduleListSync(self, *_args):
        """DP-6499. One sizing pass per event-loop turn, not one per row.

        MEASURED live (Plan 50 window leg ``surfaces500``): a 500-body import
        inserts 500 rows, each insert re-walked every row to size the list,
        and the GUI thread was held 36.8 s. The rows land, then the list is
        sized once."""
        timer = getattr(self, '_listSyncTimer', None)
        if timer is None:
            # DP-360. Model signals still fire while the page is torn down;
            # a timer parented on a deleted widget raised from the slot.
            if not shiboken6.isValid(self._widget):
                return
            from PySide6.QtCore import QTimer
            timer = QTimer(self._widget)
            timer.setSingleShot(True)
            timer.setInterval(0)
            timer.timeout.connect(self._syncListEmptyState)
            self._listSyncTimer = timer
        if shiboken6.isValid(timer):
            timer.start()

    def _syncListEmptyState(self, *_args):
        tree = self._ui.geometryList
        label = getattr(self, '_listEmpty', None)
        if label is None:
            return
        # The model signals can fire while the widgets are being torn down.
        if not (shiboken6.isValid(tree) and shiboken6.isValid(label)):
            return
        empty = tree.model().rowCount() == 0
        label.setVisible(empty)
        self._setSlack(empty)
        if empty:
            tree.setMinimumHeight(0)
            tree.setMaximumHeight(self.EMPTY_LIST_HEIGHT)
        else:
            tree.setMinimumHeight(self._fitListMinimum(tree))
            tree.setMaximumHeight(16777215)

    #: Plan 44 FIT (DP-2667/2668). The list's floor follows its rows, up to the
    #: floor the form gives it: two rows are not a 180 px rectangle, and on a
    #: meshed case that rectangle took Geometry 126 px past the 1280x800 sheet.
    LIST_SPARE_ROWS = 0

    def _fitListMinimum(self, tree) -> int:
        """Header, every row and the spare rows, never above the form's."""
        model = tree.model()

        def shown(parent) -> int:
            count = 0
            for row in range(model.rowCount(parent)):
                index = model.index(row, 0, parent)
                count += 1
                # Every row, folded or not: a floor that waited for the
                # expansion would clip the rows the expansion shows.
                count += shown(index)
            return count

        rows = shown(tree.rootIndex()) + self.LIST_SPARE_ROWS
        row_height = max(tree.sizeHintForRow(0), tree.fontMetrics().height() + 8, 22)
        header = 0 if tree.isHeaderHidden() else max(tree.header().height(), 24)
        wanted = header + rows * row_height + 2 * tree.frameWidth() + 6
        return max(self.EMPTY_LIST_HEIGHT, min(wanted, self._listNormalMinimum))

    #: DP-6737. The icon of each secondary action, by its MF20 rank.
    _TOOL_ICONS = {-1: ':/graphicsIcons/isolate.svg',
                   0: ':/graphicsIcons/construct.svg',
                   1: ':/graphicsIcons/convertSurface.svg',
                   2: ':/graphicsIcons/outerDomain.svg',
                   3: ':/graphicsIcons/volume.svg',
                   4: ':/graphicsIcons/face.svg'}

    def _mountToolLink(self, importButton, link, rank):
        """DP-7025. Put a secondary Geometry action in the tool column.

        Import and Add are the page's two actions. Construct, Convert CAD
        and Farfield sit under them, one beneath the other: in one row they
        were wider than the panel and the last one was cut off. They are the
        same buttons, in the order *rank* gives.
        """
        from foammesh.view.widgets.link_button import (
            as_tool_action, tool_column)

        buttonsRow = importButton.parentWidget()
        pageLayout = self._widget.layout() if self._widget is not None else None
        if pageLayout is None or pageLayout.indexOf(buttonsRow) < 0:
            # No page layout around the buttons (an isolated test): keep the
            # old place, next to Import.
            buttonsRow.layout().insertWidget(
                buttonsRow.layout().indexOf(importButton), link)
            return
        row = self._toolLinks
        if row is None:
            row = tool_column(self._widget, 'geometryToolLinks')
            # One column on the page, so that Set-up data…, which a locked
            # page leaves on, is spaced as the rows above it are.
            tools = tool_column(self._widget, 'geometryTools')
            tools.layout().addWidget(row)
            pageLayout.insertWidget(pageLayout.indexOf(buttonsRow) + 1, tools)
            self._toolLinks = row
            # The link row holds the page's secondary actions; a locked page
            # greys them with the Import/Add row.
            row.setEnabled(self._ui.geometryButtons.isEnabled())
        box = row.layout()
        link.setParent(row)
        link.setProperty('mf20Rank', rank)
        # DP-6737. Tools with an icon each, not blue links.
        as_tool_action(link, self._TOOL_ICONS.get(rank, ''))
        position = 0
        for index in range(box.count()):
            other = box.itemAt(index).widget()
            if other is not None and other.property('mf20Rank') is not None                     and other.property('mf20Rank') < rank:
                position = index + 1
        box.insertWidget(position, link)

    def _stackAddEntry(self, importButton):
        """DP-7025. Import file… across the page, Refinement shape… under it.

        Side by side they were 262 px with the page's margins, in a panel
        that gives the page 246. Import is the page's main action; everything
        else that adds something is in the column under it.
        """
        add = getattr(self._ui, 'add', None)
        if add is None or self._toolLinks is None:
            return
        box = importButton.parentWidget().layout()
        for index in reversed(range(box.count())):
            if box.itemAt(index).spacerItem() is not None:
                box.takeAt(index)
        importButton.setSizePolicy(QSizePolicy.Policy.Expanding,
                                   importButton.sizePolicy().verticalPolicy())
        # The page's own row spacing stands above and below it.
        box.setContentsMargins(0, 0, 0, 0)
        self._mountToolLink(importButton, add, -1)

    def toolLinksRow(self):
        """The column of secondary Geometry actions, or None before it is built."""
        return self._toolLinks

    def _ensureConvertCadButton(self, cadEntries=None):
        """Mount the explicit 'Convert CAD to surface' button (Plan 42 SG22 Q1).

        A case that mixes a solid model with a surface mesh is refused by
        Gmsh, which imports one kind per job. This is the way out, and it is a
        button: nothing converts a CAD source behind the user's back.

        Plan 54 R2. It shows on a Gmsh case that mixes a solid model with a
        surface mesh, which is the one case that needs it. snappyHexMesh
        reads the facets of a CAD source as they are (CAD tessellation sets
        them), so the button is not there.
        """
        button = getattr(getattr(self, '_ui', None), 'import_', None)
        if button is None:
            return
        layout = button.parentWidget().layout()
        if layout is None:
            return
        if self._convertCad is None:
            self._convertCad = QPushButton(
                self.tr('Convert CAD to surface'), button.parentWidget())
            self._convertCad.setObjectName('geometryConvertCad')
            self._convertCad.setToolTip(self.tr(
                'Facet the STEP, IGES or BREP sources into surface files so '
                'the case is surfaces only; the CAD file is kept. Gmsh needs '
                'this when a case mixes CAD with STL or OBJ.'))
            self._convertCad.clicked.connect(self._convertCadClicked)
            self._mountToolLink(button, self._convertCad, 1)
        if cadEntries is None:
            cadEntries = self._cadEntries()
        from foammesh.core.geometry.store import is_cad_entry
        cad = any(is_cad_entry(entry) for entry in cadEntries)
        meshes = any(not is_cad_entry(entry)
                     for entry in self._storeEntries())
        self._convertCad.setVisible(cad and meshes and self._onGmsh())

    @qasync.asyncSlot()
    async def _convertCadClicked(self):
        """Say what the conversion will do, then do it on a yes.

        The preview states the chord tolerance and angle each source is
        faceted at and the triangles it gives; the result states the files
        written. The deflection is the one the CAD tessellation panel shows
        and re-facets with, so it is changed there and not here.
        """
        from foammesh.core.facade.errors import FacadeError

        try:
            preview = await app.facadeClient.run(
                'geometry.cad.convert_to_surface', {'preview': True})
        except FacadeError as ex:
            await modal(messages.warning, self._widget,
                        self.tr('Could not convert CAD to surface'), str(ex))
            return
        lines = [self._convertLine(item)
                 for item in preview.payload.get('converted') or ()]
        confirmed = await AsyncMessageBox().confirm(
            self._widget, self.tr('Convert CAD to surface'),
            self.tr('These sources become surface files, faceted as they '
                    'are now (change the deflection under CAD tessellation '
                    'first if needed):\n\n{0}\n\nThe CAD files are kept. '
                    'Continue?').format('\n'.join(lines)))
        if not confirmed:
            return
        try:
            done = await app.facadeClient.run(
                'geometry.cad.convert_to_surface', {})
        except FacadeError as ex:
            await modal(messages.warning, self._widget,
                        self.tr('Could not convert CAD to surface'), str(ex))
            return
        self._reloadFromDatabase()
        self._ensureCadPanel()
        written = done.payload.get('files_written') or ()
        await AsyncMessageBox().information(
            self._widget, self.tr('Convert CAD to surface'),
            self.tr('{0} written:\n{1}').format(
                count_text(len(written), 'surface file'), '\n'.join(written)))

    def _convertLine(self, item) -> str:
        return self.tr('{0}: {1:,} triangles at {2:g} m chord tolerance, '
                       '{3:g} degrees').format(
            item['name'], int(item['triangles']),
            item['linear_deflection_m'], item['angular_deflection_deg'])

    # -- Geometry > Construct... (Plan 42 SG21, D6) ------------------------- #

    def _ensureConstructButton(self):
        """Mount the entry that combines, makes and moves solids.

        D6. Booleans, primitives and transforms are made here, before the
        engine is chosen, on the Gmsh OpenCASCADE kernel, and the result comes
        back through the one shared import. So the entry is the same for both
        engines. ``Add shape`` makes OpenFOAM refinement shapes, which a Gmsh
        case never reads; it is hidden while Gmsh is the chosen engine.
        """
        button = getattr(getattr(self, '_ui', None), 'import_', None)
        if button is None:
            return
        layout = button.parentWidget().layout()
        if layout is None:
            return
        if self._constructButton is None:
            # Plan 54 W4 (Q10). "Construct…" reads Build solid…; the
            # object name and the operations keep their ids.
            self._constructButton = QPushButton(
                self.tr('Build solid…'), button.parentWidget())
            self._constructButton.setObjectName('geometryConstruct')
            self._constructButton.setToolTip(self.tr(
                'Combine the imported solids (union, difference, '
                'intersection), make boxes, spheres and cylinders, and move, '
                'turn, scale or mirror them'))
            self._constructButton.clicked.connect(self.openConstruct)
            self._mountToolLink(button, self._constructButton, 0)
            self._stackAddEntry(button)
        self._updateAddEntry()

    # -- Geometry > Rotating or porous zone… (Plan 54 W4, Q10) -------------- #

    def _ensureZoneButton(self):
        """Mount the entry that makes the zone a propeller or a filter needs.

        One sheet writes the solid, its Type Cell zone and its interface in
        the form the kind needs (``zone_sheet.ZoneSheet``,
        ``geometry.zone.create``). It is in the row of named adds, after
        Outer domain….
        """
        button = getattr(getattr(self, '_ui', None), 'import_', None)
        if button is None or self._zoneButton is not None:
            return
        if button.parentWidget().layout() is None:
            return
        self._zoneButton = QPushButton(
            self.tr('Rotating or porous zone\u2026'), button.parentWidget())
        self._zoneButton.setObjectName('geometryZone')
        self._zoneButton.setToolTip(self.tr(
            'Make the zone a propeller, a fan or a filter needs: the solid, '
            'its type Cell zone and its interface (a frame of reference, a '
            'sliding interface or a porous zone), in one step'))
        self._zoneButton.clicked.connect(self.openZoneSheet)
        self._mountToolLink(button, self._zoneButton, 3)

    def zoneButton(self):
        return self._zoneButton

    def zoneSheet(self):
        return self._zoneSheet

    def _selectedSolid(self):
        """The solid selected in the tree, or of the selected surface."""
        view = configuration_view(app.facadeClient)
        for gId in self._selectedGeometryIds() or ():
            try:
                kind = view.getValue(f'geometry/{gId}/gType')
                volume = view.getValue(f'geometry/{gId}/volume')
            except Exception:                                # noqa: BLE001
                continue
            if str(getattr(kind, 'value', kind)) == GeometryType.VOLUME.value:
                return str(gId)
            if volume not in (None, ''):
                return str(volume)
        return None

    def openZoneSheet(self, *_args):
        """Open the zone sheet on the selected solid, if one is selected."""
        from .zone_sheet import ZoneSheet

        if self._zoneSheet is not None:
            self._zoneSheet.raise_()
            return self._zoneSheet
        try:
            selected = self._selectedSolid()
        except Exception:                                    # noqa: BLE001
            selected = None
        sheet = ZoneSheet(app.facadeClient, self._widget, selected=selected,
                          bounds=self._modelBounds())
        sheet.zoneAdded.connect(self._zoneAdded)
        sheet.finished.connect(self._zoneSheetClosed)
        self._zoneSheet = sheet
        sheet.open()
        return sheet

    def _zoneSheetClosed(self, _result=None):
        sheet, self._zoneSheet = self._zoneSheet, None
        if sheet is not None:
            sheet.deleteLater()

    def _zoneAdded(self, _geometryId=None):
        """The zone is in the case: the tree and the viewport follow."""
        self._reloadFromDatabase()

    # -- Geometry > Set-up data… (Plan 55 S7, DP-6668) ----------------------- #

    def _ensureSetupButton(self):
        """Mount the entry to what the export says about the set-up.

        A FoamCAD model brings rotating parts' centres and axes, the flow
        axis, planes and points; they are read and corrected in one sheet
        (``setup_sheet.SetupSheet``, ``setup.items.*``) on both routes. No
        mesh depends on them, so the entry has a row of its own and stays
        live while the page is locked.
        """
        from foammesh.view.widgets.link_button import as_tool_action, tool_column

        button = getattr(getattr(self, '_ui', None), 'import_', None)
        pageLayout = self._widget.layout() if self._widget is not None else None
        if (button is None or self._setupButton is not None
                or pageLayout is None or self._toolLinks is None):
            return
        self._setupButton = QPushButton(self.tr('Set-up data…'))
        self._setupButton.setObjectName('geometrySetupData')
        self._setupButton.setToolTip(self.tr(
            'The centre and axis of rotating parts, the flow axis, points and '
            'planes the export hands on to the solver set-up: read them, '
            'correct them or add them'))
        self._setupButton.clicked.connect(self.openSetupSheet)
        row = tool_column(self._widget, 'geometrySetupLinks')
        self._setupButton.setParent(row)
        as_tool_action(self._setupButton, ':/graphicsIcons/alignAxis.svg')
        row.layout().addWidget(self._setupButton)
        self._toolLinks.parentWidget().layout().addWidget(row)

    def setupButton(self):
        return self._setupButton

    def setupSheet(self):
        return self._setupSheet

    def openSetupSheet(self, *_args):
        """Open the set-up data sheet; the page stays live beside it."""
        from .setup_sheet import SetupSheet

        if self._setupSheet is not None:
            self._setupSheet.raise_()
            return self._setupSheet
        sheet = SetupSheet(app.facadeClient, self._widget,
                           surfaces=self._selectedSurfaces,
                           bounds=self._setupBounds())
        sheet.itemShown.connect(self._drawSetupItem)
        sheet.finished.connect(self._setupSheetClosed)
        self._setupSheet = sheet
        sheet.reload()
        sheet.show()
        return sheet

    def _setupSheetClosed(self, _result=None):
        sheet, self._setupSheet = self._setupSheet, None
        self._drawSetupItem(None)
        if sheet is not None:
            sheet.deleteLater()

    def _setupBounds(self):
        """The model's ``(x0, y0, z0, x1, y1, z1)``, or ``None``."""
        bounds = self._modelBounds()
        return None if bounds is None else tuple(float(v) for v in bounds)

    def _selectedSurfaces(self):
        """The selected surfaces, and those of a selected solid."""
        view = configuration_view(app.facadeClient)
        chosen = [str(gId) for gId in self._selectedGeometryIds() or ()]
        found = []
        for key, row in view.getElements('geometry').items():
            kind = row.value('gType')
            if (str(getattr(kind, 'value', kind)) == GeometryType.SURFACE.value
                    and (str(key) in chosen
                         or str(row.value('volume')) in chosen)):
                found.append(str(key))
        return found

    def _drawSetupItem(self, item):
        """Draw the sheet's chosen item in the viewport; ``None`` clears it."""
        from foammesh.rendering.setup_item_actor import setupItemActor, shapes

        display = getattr(getattr(app, 'window', None), 'displayControl', None)
        old, self._setupActor = self._setupActor, None
        if display is None:
            return
        if old is not None:
            display.removeOverlay(old)
        if not item:
            return
        self._setupActor = setupItemActor(shapes(
            item['section'], item['fields'], self._setupBounds()))
        if self._setupActor is not None:
            display.addOverlay(self._setupActor)

    # -- Geometry > Add periodic pair… (Plan 54 W3, Q9) ---------------------- #

    def _ensurePeriodicButton(self):
        """Mount the entry that brings the Gmsh Periodic step back.

        On Gmsh the Periodic step is a row only while the model holds a
        periodic pair. A model that has none shows no such step, so the way
        to one is here, where the surfaces are: the press opens the Periodic
        pairs section and its Add. snappyHexMesh has no Periodic step and
        makes its pairs in the same section, so the entry is Gmsh's.
        """
        button = getattr(getattr(self, '_ui', None), 'import_', None)
        if button is None or self._periodicButton is not None:
            return
        if button.parentWidget().layout() is None:
            return
        self._periodicButton = QPushButton(
            self.tr('Add periodic pair\u2026'), button.parentWidget())
        self._periodicButton.setObjectName('geometryAddPeriodicPair')
        self._periodicButton.setToolTip(self.tr(
            'Pair two surfaces that repeat. With a pair in the model the '
            'Periodic step is shown after Layers.'))
        self._periodicButton.clicked.connect(self.addPeriodicPair)
        self._mountToolLink(button, self._periodicButton, 4)
        self._updatePeriodicEntry()

    def periodicButton(self):
        return self._periodicButton

    def _updatePeriodicEntry(self):
        if self._periodicButton is not None:
            self._periodicButton.setVisible(self._onGmsh())

    def addPeriodicPair(self, *_args):
        """Open the Periodic pairs section and its Add."""
        self._ensureInterfacePairPanel()
        if self._interfacePairsFolder is not None:
            self._interfacePairsFolder.setChecked(True)
        panel = self._interfacePairs
        if panel is None:
            return
        panel.open_add_dialog()

    def _syncPeriodicStep(self):
        """Plan 54 W3. The Periodic row follows the pairs of the model."""
        branch = getattr(_stepManager(), '_methodBranch', None)
        refresh = getattr(branch, 'refreshConditionalRows', None)
        if callable(refresh):
            try:
                refresh()
            except Exception:                                # noqa: BLE001
                pass

    # -- the Gmsh geometry tools (Plan 54 W2) -------------------------------- #

    def _ensureGmshSection(self):
        """Show the Gmsh picking section on this page while Gmsh offers it.

        The Gmsh step "Edit geometry" is merged away: picking, physical
        groups and the Gmsh geometry options are a section of this page
        (``gmsh_workflow.geometry_sections``). The page of the task builds
        them; they are put in here when it does, and leave with it.
        """
        if self._gmshSection is not None or self._widget.layout() is None:
            return
        from foammesh.view.gmsh_workflow import geometry_sections as sections

        self._gmshSection = sections
        sections.host(sections.GEOMETRY, self._attachGmshSection,
                      self._widget)

    def _attachGmshSection(self, section) -> None:
        layout = self._widget.layout()
        index = (layout.indexOf(self._interfacePairsFolder)
                 if self._interfacePairsFolder is not None else -1)
        if index < 0:
            self._addRow(layout, section)
        else:
            layout.insertWidget(index, section)
        section.setVisible(True)
        section.setEnabled(not self._locked)
        self._updateConstructEntry()

    def gmshSection(self):
        """The Gmsh picking section shown on this page, or ``None``."""
        from foammesh.view.gmsh_workflow import geometry_sections as sections

        section = sections.section(sections.GEOMETRY)
        return section if (section is not None and section.parent()
                           is self._widget) else None

    def _gmshGeometryTask(self):
        """The page of the Gmsh geometry task, whose options are here."""
        from foammesh.view.gmsh_workflow import geometry_sections as sections

        return sections.owner(sections.GEOMETRY)

    async def save(self):
        """Write what the Gmsh section holds unsaved (its geometry options).

        Plan 54 W2. The options were committed by the Update of the row
        that is merged away; here they go with the page, as its other
        edits do.
        """
        task = self._gmshGeometryTask()
        if task is not None and getattr(task, 'is_dirty', False):
            return bool(await task.save())
        return True

    def _updateAddEntry(self):
        """Add shape is on the page for both engines (SG22).

        The Geometry step is before the engine fork and reads no engine. The
        shapes it adds are snappyHexMesh search shapes; a Gmsh case that holds
        one is told so on the Gmsh compute page (derivation warning).
        """
        add = getattr(self._ui, 'add', None)
        if add is not None:
            add.setVisible(True)
        self._updateConstructEntry()

    def _updateConstructEntry(self):
        """DP-6103. Construct combines and makes solid models; on a case of
        surface meshes it can only add a CAD solid, which makes the case
        mixed CAD + STL, which Gmsh refuses. It says so and stays off."""
        button = self._constructButton
        if button is None:
            return
        entries = self._storeEntries()
        meshes = [entry for entry in entries if not entry.get('cad_artifact')]
        if not getattr(button, '_plainTip', None):
            button._plainTip = button.toolTip()
        # Plan 54 W2. On Gmsh the window also carries the Gmsh session
        # builder, which works on whatever model the session holds.
        builder = self._gmshBuilderOffered()
        button.setEnabled(not meshes or builder)
        button.setToolTip(self.tr(
            'Build solid works on solid models (STEP, IGES, BREP). This '
            'case holds surface meshes ({0}), which cannot be combined, and '
            'a solid added beside them makes a mixed case Gmsh '
            'refuses.').format(
                ', '.join(str(entry.get('name') or '') for entry in meshes))
            if meshes and not builder else button._plainTip)

    def _gmshBuilderOffered(self) -> bool:
        """Whether a Gmsh case offers its session builder (Plan 54 W2)."""
        if not self._onGmsh():
            return False
        from foammesh.view.gmsh_workflow import geometry_sections as sections
        return sections.section(sections.BUILD) is not None

    @staticmethod
    def _storeEntries():
        project = getattr(app, 'project', None)
        if project is None or getattr(project, 'path', None) is None:
            return []
        try:
            from foammesh.core.geometry import GeometryArtifactStore
            return GeometryArtifactStore(project.path).entries()
        except (OSError, ValueError):
            return []

    def constructDialog(self):
        return self._constructDialog

    def openConstruct(self):
        """Open the Build solid window (built once, kept for the page)."""
        from pathlib import Path

        from .construct_panel import ConstructDialog, ConstructPanel

        if self._constructDialog is None:
            work = Path(app.project.path) / 'construct'
            panel = ConstructPanel(self._storeEntries, lambda: work)
            panel.resultReady.connect(self._constructResult)
            # DP-7075. The list says it is being updated from the click on.
            panel.adding.connect(self._buildAddingChanged)
            self._constructDialog = ConstructDialog(panel, self._widget)
        self._constructDialog.panel.refresh()
        self._constructDialog.show()
        self._constructDialog.raise_()
        return self._constructDialog

    def _buildAddingChanged(self, on: bool) -> None:
        self._showBuildInProgress(on)

    @qasync.asyncSlot(str, list)
    async def _constructResult(self, path, sourceIds):
        """Bring the constructed STEP in as any file, then drop its sources."""
        from pathlib import Path

        panel = self._constructDialog.panel
        # DP-7075. The panel shut its buttons at Add to the case; the list
        # says it is being updated (``_showBuildInProgress``) until the
        # import and the removal of the sources are done, either way.
        self._showBuildInProgress(True)
        try:
            await self.importFiles([Path(path)])
            if sourceIds:
                await self.removeSourceGeometries(sourceIds)
        except Exception as ex:                          # noqa: BLE001
            panel._say(str(ex) or ex.__class__.__name__)
            return
        finally:
            panel.setAdding(False)
            self._showBuildInProgress(False)
        panel.closeSession()
        panel.startOver()
        panel._say(self.tr('The constructed geometry is in the case.'))

    def _showBuildInProgress(self, on: bool) -> None:
        """DP-7075. Say the Geometry list is being updated by Build solid.

        From Add to the case until the built solid is imported and the
        shapes it was made from are removed, the list still holds the old
        bodies (3 s after the click on ERE-2 it showed duct and sphere; 12 s
        after it, the one fused body). A line under the list says the work
        is going on and the list is shut, so the old rows are not taken for
        the result or edited half-way through.
        """
        on = bool(on)
        tree = getattr(self._ui, 'geometryList', None)
        label = getattr(self, '_buildWorking', None)
        if label is None and on and self._widget is not None:
            layout = self._widget.layout()
            label = QLabel(self.tr(
                'Adding the built solid to the case… The list shows it, '
                'without the shapes it was made from, when the import is '
                'done.'), self._widget)
            label.setObjectName('geometryListWorking')
            label.setWordWrap(True)
            label.setProperty('foammeshRole', 'busyState')
            label.setAccessibleName(self.tr('Geometry list is being updated'))
            if layout is not None and tree is not None \
                    and layout.indexOf(tree) >= 0:
                layout.insertWidget(layout.indexOf(tree) + 1, label)
            self._buildWorking = label
        if label is not None:
            label.setVisible(on)
        if tree is not None:
            tree.setEnabled(not on)
        self._buildInProgress = on

    def buildInProgress(self) -> bool:
        """DP-7075. Build solid's Add to the case is still under way."""
        return bool(getattr(self, '_buildInProgress', False))

    async def removeSourceGeometries(self, geometryIds):
        """Remove the rows (volumes and surfaces) of these imported sources."""
        ids = {str(i) for i in geometryIds if i}
        if not ids:
            return

        def of(element):
            try:
                return str(element['geometryId'])
            except (KeyError, TypeError):
                return ''

        db = app.facadeClient.checkout()
        rows = db.getElements('geometry', lambda i, e: of(e) in ids)
        surfaces = {g: e for g, e in rows.items()
                    if e.value('gType') == GeometryType.SURFACE.value}
        volumes = [g for g in rows if g not in surfaces]
        for gId, surface in surfaces.items():
            if surface.value('path'):
                db.removeGeometryPolyData(surface.value('path'))
            db.removeElement('geometry', gId)
        for gId in volumes:
            db.removeElement('geometry', gId)
        await app.facadeClient.commit_working_copy(db, action='update geometry')
        self._reloadFromDatabase()
        self._updateNextStepAvailable()

    # -- Geometry > Farfield... (Plan 37) ----------------------------------- #

    def _ensureFarfieldButton(self):
        """Mount Farfield... beside Add, and say what it will do.

        The farfield is not one of Add's shapes (DP-668 keeps those as
        refinement and zone shapes): it is the one ``gmsh/farfield`` record
        both engines build as the outer boundary, so it has its own entry,
        which reads Edit farfield... once there is one. It sits in the same
        button row as Import and Add, so the page's lock greys it with them.
        """
        button = getattr(self._ui, 'add', None)
        if button is None:
            return
        layout = button.parentWidget().layout()
        if layout is None:
            # Isolated widget tests do not build the generated page.
            return
        if self._farfieldButton is None:
            # Plan 54 W4 (Q10). "Farfield…" reads Outer domain…; the
            # object name, the fields and the record keep their ids.
            self._farfieldButton = QPushButton(
                self.tr('Outer domain\u2026'), button.parentWidget())
            self._farfieldButton.setObjectName('geometryFarfield')
            self._farfieldButton.clicked.connect(self._openFarfield)
            self._mountToolLink(button, self._farfieldButton, 2)
        self._updateFarfieldEntry()

    def farfieldButton(self):
        return self._farfieldButton

    def _updateFarfieldEntry(self):
        """Label, availability and tooltip of the entry, from the case."""
        button = self._farfieldButton
        if button is None:
            return
        from .geometry_list import readFarfield

        try:
            spec = readFarfield(configuration_view(app.facadeClient))
        except Exception:                                    # noqa: BLE001
            spec = None
        button.setText(self.tr('Edit outer domain\u2026')
                       if spec is not None
                       else self.tr('Outer domain\u2026'))
        # SG22b: the farfield is an intent stored with the case; it is
        # authored here with any engine or none, and built by the engine
        # chosen after the fork.
        button.setEnabled(True)
        button.setToolTip(self.tr(
            'The outer boundary of an external-flow domain: a box, sphere or '
            'cylinder around the geometry, with the bodies cut out of it. '
            'The mesher builds it.'))

    def _modelBounds(self):
        """The model's extent in Gmsh order, or ``None`` with no geometry."""
        from foammesh.core.mesh import snappy_farfield

        manager = self._geometryManager or getattr(
            getattr(app, 'window', None), 'geometryManager', None)
        surfaces = getattr(manager, 'getSurfaceBounds', None)
        try:
            extent = surfaces() if surfaces is not None else None
            return (None if extent is None
                    else snappy_farfield.gmsh_bounds(extent.toTuple()))
        except Exception:                                    # noqa: BLE001
            return None

    def _openFarfield(self):
        """Open the farfield editor -- unless the page is locked, which is
        said rather than swallowed."""
        from .farfield_dialog import FarfieldDialog

        if self._locked:
            messages.warning(
                self._widget, self.tr('Geometry locked'),
                self.tr('The outer domain is part of the prepared geometry, '
                        'so it can no longer be changed here. The padlock on '
                        'this step\'s tab unlocks it; unlocking discards the '
                        'prepared geometry and everything meshed from it.'))
            return None
        if self._farfieldDialog is not None:
            self._farfieldDialog.raise_()
            return self._farfieldDialog
        dialog = FarfieldDialog(
            app.facadeClient, self._widget, bounds=self._modelBounds())
        dialog.farfieldChanged.connect(self._farfieldEdited)
        dialog.finished.connect(self._farfieldDialogClosed)
        self._farfieldDialog = dialog
        dialog.open()
        return dialog

    def farfieldDialog(self):
        return self._farfieldDialog

    def _farfieldDialogClosed(self, _result=None):
        dialog, self._farfieldDialog = self._farfieldDialog, None
        if dialog is not None:
            dialog.deleteLater()

    def _farfieldEdited(self):
        """The record changed: the row, the entry and the drawing follow."""
        refresh = getattr(self._list, 'refreshFarfield', None)
        if refresh is not None:
            refresh()
        self._updateFarfieldEntry()
        self._showFarfieldOverlay(True)

    def _farfieldContextMenu(self):
        if self._farfieldMenu is None:
            menu = QMenu(self._widget)
            menu.setObjectName('geometryFarfieldMenu')
            farfieldEdit = QAction(self.tr('Edit outer domain\u2026'), menu)
            farfieldEdit.setObjectName('geometryFarfieldEdit')
            farfieldEdit.triggered.connect(self._openFarfield)
            farfieldRemove = QAction(self.tr('Remove outer domain'), menu)
            farfieldRemove.setObjectName('geometryFarfieldRemove')
            farfieldRemove.setToolTip(self.tr(
                'Switch the outer domain off; its shape and size are kept '
                'for when it is switched on again'))
            farfieldRemove.triggered.connect(self._removeFarfield)
            menu.addAction(farfieldEdit)
            menu.addAction(farfieldRemove)
            self._farfieldMenu = menu
        remove = self._farfieldMenu.findChild(QAction, 'geometryFarfieldRemove')
        remove.setVisible(not self._locked)
        return self._farfieldMenu

    @qasync.asyncSlot()
    async def _removeFarfield(self):
        await self.removeFarfield()

    async def removeFarfield(self) -> bool:
        """Remove on the Farfield row: the farfield is switched off."""
        from foammesh.core.facade.domain_operations import TaskLockedError
        from foammesh.core.facade.errors import FacadeError
        from .farfield_dialog import lock_text, switch_off

        if self._locked:
            return False
        try:
            await switch_off(app.facadeClient)
        except TaskLockedError as error:
            await modal(
                messages.warning,
                self._widget, self.tr('Outer domain locked'),
                self.tr(lock_text(error)))
            return False
        except FacadeError as error:
            await modal(
                messages.warning,
                self._widget, self.tr('Outer domain'),
                self.tr('The outer domain was not switched off: '
                        '{0}').format(error))
            return False
        self._farfieldEdited()
        return True

    def _showFarfieldOverlay(self, shown: bool) -> None:
        """Draw the farfield in the viewport while this page is up.

        The actors are UF14's (``farfield_actor``), resolved around the
        surfaces' extent the way a run resolves them, and labelled with the
        shape (patch names are an engine's, so they come after the fork).
        """
        display = getattr(getattr(app, 'window', None), 'displayControl', None)
        if display is None:
            self._farfieldActors = ()
            return
        for actor in self._farfieldActors:
            try:
                display.removeOverlay(actor)
            except Exception:                                # noqa: BLE001
                pass
        self._farfieldActors = ()
        if not shown:
            return
        from foammesh.core.mesh import snappy_farfield
        from foammesh.rendering.farfield_actor import (
            farfieldActor, farfieldLabelActor)

        try:
            spec = snappy_farfield.active(app.facadeClient.checkout())
        except Exception:                                    # noqa: BLE001
            return
        bounds = self._modelBounds()
        if spec is None or bounds is None:
            return
        try:
            primitive = spec.resolve(bounds)
        except ValueError:
            return
        # No engine yet: the label names the shape, not an engine's patches.
        self._farfieldActors = (farfieldActor(primitive),
                                farfieldLabelActor(primitive, ''))
        for actor in self._farfieldActors:
            display.addOverlay(actor)

    def farfieldActors(self):
        return self._farfieldActors

    @qasync.asyncSlot()
    async def _importClicked(self):
        self._dialog = ImportDialog(self._widget)
        self._dialog.accepted.connect(self._importSTL)
        self._lendGmshImport(self._dialog)
        self._dialog.open()

    def _lendGmshImport(self, dialog) -> None:
        """Plan 54 W2. On Gmsh, Import file… also carries "Open or merge a
        file" (a script, CAD, surface or mesh file Gmsh alone reads), as a
        section above the dialog's buttons. It is the Gmsh page's panel,
        lent for as long as the dialog is open."""
        if not self._onGmsh():
            return
        from foammesh.view.gmsh_workflow import geometry_sections as sections

        layout = dialog.layout()
        if layout is None or sections.section(sections.IMPORT) is None:
            return
        buttons = getattr(getattr(dialog, '_ui', None), 'buttonBox', None)
        index = layout.indexOf(buttons) if buttons is not None else -1
        sections.lend(sections.IMPORT, layout, index)
        dialog.finished.connect(
            lambda *_a: sections.take_back(sections.IMPORT))

    async def openImportDialog(self):
        """Shared File-menu entry point for the existing geometry workflow."""
        if not self._loaded:
            self.load()
        await self._importClicked()

    async def importFiles(self, files):
        """Import these files as the Import dialog's OK would (Plan 40 UXA8).

        Opening an example brings a model in without asking for a file. The
        dialog is built and filled but never shown, so the same refusals and
        the same import run as when a user chose the files themselves.
        """
        if not self._loaded:
            self.load()
        dialog = ImportDialog(self._widget)
        for path in files:
            dialog._ui.files.addItem(str(path))
        refusal = dialog.refusal()
        if refusal:
            raise ValueError(refusal)
        self._dialog = dialog
        await self._importSTL()

    def _addClicked(self):
        self._dialog = GeometryAddDialog(self._widget)
        self._dialog.shapeSelected.connect(self._openAddDialog)
        self._dialog.open()

    def _openAddDialog(self, shape):
        def addVolume():
            self._addVolume(self._dialog.gId())

        self._dialog = self._newVolumeDialog()
        self._dialog.setupForAdding(shape)
        self._dialog.accepted.connect(addVolume)
        self._dialog.open()

    def _openEditDialog(self):
        def updateVolume():
            gId = self._dialog.gId()
            if getattr(self._dialog, 'geometryMoved', False):
                self._reloadFromDatabase()
                return
            db = app.facadeClient.checkout()
            volume = db.getElement('geometry',  gId)
            self._list.update(gId, volume)
            self._geometryManager.updateCustomSurfaces(volume, self._list.childSurfaces(gId))
            # R127. Opening the editor emits stepReset, which the step manager
            # wires unconditionally to disableNextButton, so accepting an edit
            # left Next grey until the user navigated away and back. Nothing on
            # the accept path re-asserted it; this does.
            self._updateNextStepAvailable()

        def updateSurfaces():
            # DP-6089. Automatic pairing may have cut the bodies: the rows
            # the dialog was opened on can be gone and the interface surfaces
            # are new, so the whole page is rebuilt. Re-reading the old rows left the cut out of the viewport.
            if getattr(self._dialog, 'geometryRebuilt', False) \
                    or getattr(self._dialog, 'geometryMoved', False):
                self._reloadFromDatabase()
            else:
                self._surfacesEdited(self._dialog.gIds())

        items = self._list.selectedItems()
        if not items:
            # DP-454/DP-437. Both of the product's own ways in guard this --
            # the double click at `:566` and the context menu at `:570` each
            # test the selection first -- so an empty one arrives only from
            # code, and what it used to produce was `IndexError: list index
            # out of range` from `SurfaceDialog._load` indexing `_gIds[0]`.
            # That traceback names neither the editor nor the geometry, which
            # is how eight of them in a row were recorded as eight opaque
            # gaps. This says what was asked for and what the tree held.
            showing = self._list.rowIDs()
            raise LookupError(
                'the geometry editor was asked to open on an empty selection; '
                + ('the geometry list has not been loaded' if showing is None
                   else 'the list holds '
                        + count_text(len(showing), 'row')))

        sources = {}
        if len(items) == 1 and items[0].isVolume():
            gId = str(items[0].gId())
            for sId in self._list.childSurfaces(gId):
                actorInfo = self._geometryManager.actorInfo(sId)
                self._backupActor(actorInfo)
                if actorInfo is not None:
                    sources[sId] = actorInfo.dataSet()

            self._dialog = self._newVolumeDialog()
            self._dialog.setupForEdit(gId, sources)
            self._dialog.accepted.connect(updateVolume)
            self._dialog.open()
        else:
            if len(items) == 1 and items[0].isSurface():
                # R45/R146. A child surface -- which is what a split delivers,
                # and the only kind whose name says nothing -- used to reach
                # the dialog with no source mesh at all, so it got neither the
                # highlight nor the measurements that identify it. The
                # transform widget is still confined to top-level surfaces;
                # SurfaceDialog decides that from the element's own `volume`.
                gId = str(items[0].gId())
                actorInfo = self._geometryManager.actorInfo(gId)
                self._backupActor(actorInfo)
                if actorInfo is not None:
                    sources[gId] = actorInfo.dataSet()

            self._dialog = SurfaceDialog(self._widget, self._ui.renderingView)
            if self._locked or not self._ui.geometryButtons.isEnabled():
                self._dialog.disableEdit()
                self._lockedDialogNote(self._dialog)

            self._dialog.setData([item.gId() for item in items], sources)
            self._dialog.finished.connect(self._restoreActors)
            self._dialog.accepted.connect(updateSurfaces)
            self._dialog.open()

    @qasync.asyncSlot()
    async def _removeGeometry(self):
        if not await AsyncMessageBox().confirm(self._widget, self.tr('Remove geometries'),
                                               self.tr('Are you sure you want to remove the selected items?')):
            return

        items = self._list.selectedItems()

        volume = None
        if len(items) == 1 and items[0].isVolume():
            volume = str(items[0].gId())
            surfaces = self._list.childSurfaces(volume)
        elif not any([item.geometry().value('volume') for item in items]):
            surfaces = {item.gId(): item.geometry() for item in items}
        else:
            await AsyncMessageBox().warning(self._widget, self.tr('Delete surfaces'),
                                                self.tr('Surfaces contained in a volume cannot be deleted.'))
            return

        db = app.facadeClient.checkout()

        for gId, surface in surfaces.items():
            db.removeGeometryPolyData(surface.value('path'))
            db.removeElement('geometry', gId)
            self._list.remove(gId)
        self._geometryManager.removeGeometry(surfaces)

        if volume:
            db.removeElement('geometry', volume)
            self._list.remove(volume)
            self._geometryManager.removeGeometry([volume])

        await app.facadeClient.commit_working_copy(db, action='update geometry')

        # DP-6100. The boundary actions, the Construct table, the model size
        # and the farfield all read what the removal changed: one rebuild.
        self._reloadFromDatabase()

        self.geometryRemoved.emit()

    @qasync.asyncSlot()
    async def _importSTL(self):
        from foammesh.core.facade.errors import FacadeError
        from foammesh.core.geometry.cad import CAD_SUFFIXES, is_available, CAD_INSTALL_HINT
        files = self._dialog.files()
        cadFiles = [f for f in files if f.suffix.lower() in CAD_SUFFIXES]
        surfaceFiles = [f for f in files if f.suffix.lower() not in CAD_SUFFIXES]
        # DP-637. The angle is read before anything is imported: a bare
        # float() further down raised out of this slot after the CAD half of
        # a mixed selection had already gone in. The dialog refuses an
        # unreadable angle at OK; this answers any other caller the same way.
        splitAngle = None
        angleText = self._dialog.featureAngle()
        if surfaceFiles and angleText not in (None, ''):
            try:
                splitAngle = parseFeatureAngle(angleText)
            except ValueError as ex:
                await modal(
                    messages.warning,
                    self._widget, self.tr('Import geometry'), str(ex))
                return

        # STL and OBJ carry no unit, so the dialog asked. STEP and IGES say
        # what they were written in, and the answer only reaches a BREP, which
        # does not. Convert before any of it is stored: the viewport, the
        # geometry database and the artifact the mesher reads must all agree,
        # and a case where they disagree about scale is worse than one that
        # is uniformly wrong.
        unit = self._dialog.unit()
        # Plan 40 UXB3 (Q4): the project display unit defaults to the import
        # unit of the first geometry.
        from foammesh.core import display_unit
        display_unit.adopt_import_unit(unit)
        # F-10. The deflection the CAD panel shows is the one the part is
        # faceted at. Nothing could set it before: the importer's constant
        # decided it, and the tessellation the mesher read was not even the
        # one on screen.
        tessellation = self._cadTessellation()
        volumes, surfaces = [], []
        if cadFiles:
            # CAD (STEP/IGES/BREP) import -> tessellated per-face surfaces.
            # Only the CAD files go this way: a mixed selection used to hand
            # its STL files to the CAD reader as well, which failed the whole
            # import.
            if not is_available():
                await AsyncMessageBox().warning(
                    self._widget, self.tr('CAD support'), CAD_INSTALL_HINT)
                return
            try:
                volumes, surfaces = await self._importThroughStore(
                    cadFiles, unit, tessellation=tessellation)
            except (RuntimeError, OSError, ValueError, FacadeError) as ex:
                await modal(
                    messages.warning,
                    self._widget, self.tr('Geometry loading error'), str(ex))
                return
        if surfaceFiles:
            if splitAngle is not None:
                # DP-819. The pieces take palette slots after every surface
                # already in the case (and any CAD faces this import writes
                # first), so the preview starts its colours there too.
                splitDialog = SplitDialog(
                    self._widget, surfaceFiles, splitAngle,
                    firstSlot=self._nextPaletteSlot(volumes, surfaces))
                try:
                    await splitDialog.show()
                except asyncio.exceptions.CancelledError:
                    return
                # The dialog is where the angle and the smallest piece worth
                # keeping are chosen. The cut itself is made by the geometry
                # artifact store, whose pieces are what both meshers stage;
                # the dialog's own segmentation used to reach only this
                # database, so neither mesher ever saw a split.
                try:
                    meshVolumes, meshSurfaces = await self._splitThroughStore(
                        surfaceFiles, unit, splitDialog.featureAngle(),
                        splitDialog.minAreaFraction())
                except (RuntimeError, OSError, ValueError, FacadeError) as ex:
                    await modal(
                        messages.warning,
                        self._widget, self.tr('Geometry loading error'), str(ex))
                    return
            else:
                # Plan 30 §5.2. One write per click: the surface shown is read
                # back from the artifact that was just written, so the
                # viewport and the mesher cannot be looking at two different
                # tessellations of the same file -- and the store's copy is
                # already in metres, which is why nothing rescales here.
                try:
                    meshVolumes, meshSurfaces = await self._importThroughStore(
                        surfaceFiles, unit)
                except (RuntimeError, OSError, ValueError, FacadeError) as ex:
                    await modal(
                        messages.warning,
                        self._widget, self.tr('Geometry loading error'), str(ex))
                    return
            volumes = [*volumes, *meshVolumes]
            surfaces = [*surfaces, *meshSurfaces]

        try:
            await self._writeGeometryRows(volumes, surfaces)
        except (RuntimeError, OSError, ValueError, FacadeError) as ex:
            # RuntimeError alone let a rejected artifact import or an
            # unreadable file abort the import with nothing said.
            await modal(
                messages.warning,
                self._widget, self.tr('Geometry loading error'), str(ex))

    async def adoptStoreGeometry(self) -> int:
        """Show geometry that reached the store without this page (DP-2730).

        `geometry.import` over the local API writes the artifact store and
        nothing else; the tree, the viewport and the Preparation lock read the
        geometry rows this page writes after its own import. MEASURED on the
        packaged 1.1.3: an elbow imported over the API meshed and passed
        checkMesh while the Geometry page still said there was no geometry.
        Every store entry with no row is composed and written exactly as the
        import button would have. Returns how many entries were adopted.
        """
        project = getattr(app, 'project', None)
        if project is None or getattr(project, 'path', None) is None:
            return 0
        from pathlib import Path

        from foammesh.core.geometry import GeometryArtifactStore
        try:
            entries = GeometryArtifactStore(project.path).entries()
        except (OSError, ValueError):
            return 0

        def of(element):
            # DP-5748. simple_db's Element reads through value(); indexing it
            # raised TypeError, read as "no id", so every API import adopted
            # every store entry again and snappy refused the duplicate rows.
            try:
                return str(element.value('geometryId') or '')
            except (KeyError, LookupError):
                return ''

        db = app.facadeClient.checkout()
        known = {of(e) for e in db.getElements('geometry').values()}
        missing = [entry for entry in entries
                   if entry.get('artifact') and entry.get('geometry_id')
                   and str(entry['geometry_id']) not in known
                   and str(entry['geometry_id']) not in self._adopting]
        if not missing:
            return 0
        self._adopting.update(str(entry['geometry_id']) for entry in missing)
        try:
            importer = StlImporter()
            volumes, surfaces = [], []
            for entry in missing:
                stem = Path(str(entry.get('source') or entry.get('name')
                                or entry['geometry_id'])).stem

                def compose(entry=entry, stem=stem):
                    return _composeEntry(importer, entry, stem)

                fileVolumes, fileSurfaces = await asyncio.to_thread(compose)
                volumes.extend(fileVolumes)
                surfaces.extend(fileSurfaces)
            await self._writeGeometryRows(volumes, surfaces)
        finally:
            self._adopting.difference_update(
                str(entry['geometry_id']) for entry in missing)
        return len(missing)

    async def _writeGeometryRows(self, volumes, surfaces):
        """Add the composed volumes and surfaces to the geometry tree.

        What the import button does once the store has the artifact. The
        API import (DP-2730) arrives at the same rows through
        :meth:`adoptStoreGeometry`, so both write them one way.
        """
        addedVolumes = []
        addedSurfaces = []

        db = app.facadeClient.checkout()

        def getUniqueSeq(name, seq):
            if seq == '' and name in RESERVED_NAMES:
                seq = 1

            return db.getUniqueSeq('geometry', 'name', name, seq)

        seq = ''
        for volume in volumes:
            name = _volumeName(volume)
            seq = getUniqueSeq(name, seq)
            volumeName = name + seq
            element = db.newElement('geometry')
            element.setValue('gType', GeometryType.VOLUME)
            element.setValue('name', volumeName)
            element.setValue('shape', Shape.TRI_SURFACE_MESH.value)
            element.setValue('cfdType', CFDType.NONE.value)
            if volume:
                self._stampIdentity(element, volume[0], patch=False)
            volumeId = db.addElement('geometry', element)
            addedVolumes.append(volumeId)

            sName = f'{volumeName}_surface'
            sseq = ''
            for surface in volume:
                name = surface.sName if surface.sName and surface.sName != volumeName else sName
                sseq = db.getUniqueSeq('geometry', 'name', name, sseq)
                surfaceName = name + getUniqueSeq(name, sseq)
                element = db.newElement('geometry')
                element.setValue('gType', GeometryType.SURFACE.value)
                element.setValue('volume', volumeId)
                element.setValue('name', surfaceName)
                element.setValue('shape', Shape.TRI_SURFACE_MESH.value)
                element.setValue('cfdType', CFDType.BOUNDARY.value)
                # DP-383. The row is about to be given a name the tree can
                # show, which is not always the name the manifest holds:
                # `getUniqueSeq` suffixes a name another import already
                # took, so a second STEP's face0 becomes face01 here and
                # stays face0 there. The identity is what survives that.
                self._stampIdentity(element, surface)
                element.setValue('path', db.addGeometryPolyData(surface.polyData))
                db.addElement('geometry', element)

        for surface in surfaces:
            name = surface.sName if surface.sName else surface.fName
            seq = getUniqueSeq(name, seq)
            surfaceName = name + seq
            element = db.newElement('geometry')
            element.setValue('gType', GeometryType.SURFACE.value)
            element.setValue('name', surfaceName)
            element.setValue('shape', Shape.TRI_SURFACE_MESH.value)
            element.setValue('cfdType', CFDType.BOUNDARY.value)
            self._stampIdentity(element, surface)
            element.setValue('path', db.addGeometryPolyData(surface.polyData))
            gId = db.addElement('geometry', element)
            addedSurfaces.append(gId)

        await app.facadeClient.commit_working_copy(db, action='update geometry')

        # The sources are already persisted: every branch above imported
        # through `geometry.import` and then read the artifact back, so
        # there is nothing left to write here. This used to be a second
        # pass over the same files -- a second tessellation of every STEP,
        # at the importer's fixed deflection rather than the one shown --
        # which is how the viewport and the mesher came to disagree about
        # the same part.

        # Rebuild once from what was committed, rather than also adding
        # each element incrementally.
        #
        # Committing yields to the event loop, and the project refresh it
        # schedules already rebuilds the tree and the scene from the
        # database. Adding the same elements again afterwards gave the
        # geometry list a second, childless copy of the volume -- the
        # duplicate "duct" row -- and asked the actor manager to register
        # actors it already had, which raises. `_importSTL` catches only
        # RuntimeError, so that KeyError aborted the rest of the import
        # with nothing said.
        #
        # Both loads clear before they read, so this is idempotent and it
        # does not matter whether the scheduled refresh runs before or
        # after it.
        del addedVolumes, addedSurfaces
        self._reloadFromDatabase()

    @staticmethod
    def _stampIdentity(element, surface, patch: bool = True) -> None:
        """Record which artifact and which patch record a row stands for.

        DP-383. Nothing but the display name tied the two stores together, and
        the tree is obliged to make display names unique while the manifest is
        not, so the pair diverged on the second CAD file of any import and the
        rename that follows wrote only one of them.

        ``patch`` is false for a volume row, which stands for a whole artifact
        and for no single boundary of it.
        """
        fields = [('geometryId', getattr(surface, 'geometryId', None))]
        if patch:
            fields.append(('patchUuid', getattr(surface, 'patchUuid', None)))
        else:
            # DP-419. A volume row stands for one CAD body where the import
            # could say which, and for the whole artifact where it could not.
            fields.append(('regionUuid', getattr(surface, 'regionUuid', None)))
        for field, value in fields:
            if value:
                element.setValue(field, str(value))

    async def _importThroughStore(self, files, unit, tessellation=None):
        """Write each source to the artifact store once and show what it wrote.

        Plan 30 §5.2. Every import used to happen twice: the view read the
        file for the viewport and `geometry.import` read it again for the
        artifact. For a STEP that meant two tessellations at two deflections,
        so the faces on screen were not the faces staged for meshing, and the
        CAD panel's setting could not have reached the mesher even if it had
        been mounted. Now the store's artifact is the only tessellation, and
        the surfaces here are read back from it -- under the patch names the
        store recorded, which are the names both meshers stage.

        Returns ``(volumes, surfaces)`` the way ``StlImporter.identifyVolumes``
        does. ``tessellation`` is a mapping of TessellationParams fields and
        reaches CAD sources only; STL and OBJ arrive already faceted.
        """
        from pathlib import Path

        from foammesh.core.geometry.cad import CAD_SUFFIXES

        importer = StlImporter()
        volumes, surfaces = [], []
        for source in files:
            parameters = {'source': str(source), 'unit': unit}
            if tessellation and source.suffix.lower() in CAD_SUFFIXES:
                parameters['tessellation'] = dict(tessellation)
            imported = await app.facadeClient.run('geometry.import', parameters)
            entry = imported.payload

            def compose(entry=entry, source=source):
                return _composeEntry(importer, entry, source.stem)

            # DP-2709. Reading the artifact back and cleaning, sizing and
            # splitting it per surface is filter work on plain polydata -- no
            # render window, nothing shared -- and on CAD with many faces it
            # held the GUI thread for seconds. It runs on a worker thread;
            # this coroutine waits, so the importer is never touched by two
            # threads and a failure surfaces here exactly as it did.
            fileVolumes, fileSurfaces = await asyncio.to_thread(compose)
            volumes.extend(fileVolumes)
            surfaces.extend(fileSurfaces)
        return volumes, surfaces

    def _nextPaletteSlot(self, volumes, surfaces) -> int:
        """The slot the first piece of a split will take in the main window."""
        try:
            onScreen = int(self._geometryManager.nextPaletteSlot())
        except (AttributeError, RuntimeError, TypeError, ValueError):
            onScreen = 0
        return onScreen + sum(len(volume) for volume in volumes) + len(surfaces)

    async def _splitThroughStore(self, files, unit, angle, minAreaFraction):
        """Persist each surface, cut it in the artifact store, load the pieces.

        Returns ``(volumes, surfaces)`` the way ``StlImporter.identifyVolumes``
        does, so the rest of the import treats the pieces like any other
        loaded surface. The pieces come back from the artifact the store
        wrote, under the names its patch records carry: the tree, the
        snappy ``regions`` dictionary and the Gmsh physical groups then all
        name the same faces. A surface with no edge sharper than the angle
        stays one boundary; the store says so and the import goes on.
        """
        from pathlib import Path

        from foammesh.core.facade.errors import ValidationFailedError

        importer = StlImporter()
        volumes, surfaces = [], []
        for source in files:
            imported = await app.facadeClient.run(
                'geometry.import', {'source': str(source), 'unit': unit})
            entry = imported.payload
            geometryId = entry['geometry_id']
            artifact = Path(entry['artifact'])
            names = {}
            uuids = {}
            try:
                split = await app.facadeClient.run(
                    'geometry.patches.split_by_angle',
                    {'geometry_id': geometryId, 'angle_deg': angle,
                     'min_area_fraction': minAreaFraction})
            except ValidationFailedError as ex:
                await modal(
                    messages.warning,
                    self._widget, self.tr('Feature angle split'), str(ex))
            else:
                payload = split.payload
                artifact = artifact.with_name(
                    f"rev{payload['revision']}{artifact.suffix}")
                for row in payload.get('patches') or ():
                    if row.get('geometry_id') != geometryId:
                        continue
                    if row.get('name') and row.get('patch_uuid'):
                        uuids[row['name']] = row['patch_uuid']
                    for ref in row.get('source_refs') or ():
                        if ref.get('original_name'):
                            names[ref['original_name']] = row['name']
            def compose(artifact=artifact, names=names, uuids=uuids,
                        source=source, entry=entry, geometryId=geometryId):
                importer.loadNamedSolids(
                    artifact, names, fileName=source.stem,
                    volumeName=entry.get('name') or source.stem,
                    geometryId=geometryId, uuids=uuids)
                return importer.identifyVolumes()

            # DP-2709. Same work as `_importThroughStore`, same worker thread.
            pieceVolumes, pieceSurfaces = await asyncio.to_thread(compose)
            volumes.extend(pieceVolumes)
            surfaces.extend(pieceSurfaces)
        return volumes, surfaces

    def showStoredGeometry(self):
        """Read the tree again from the case, after a load that wrote the
        geometry rows without this page (DP-6678).

        A FoamCAD model is loaded by one facade operation into a case made
        a moment before, so this page was built on the empty case. The
        window's refresh after a commit rebuilds the scene and leaves the
        page on screen as it is (DP-363: a form the person is filling in is
        not repainted), and the tree is part of that page. MEASURED live on
        every FoamCAD load walk of 2026-12-08: the viewport and the parts
        list showed the five surfaces of the duct while the tree said "No
        geometry yet. Import a file or add a shape." until another step was
        opened and this one opened again.

        The scene is the window's to rebuild (it has, before this is
        called); only what reads the rows is read again here, as coming
        back to the page does.
        """
        if not self._loaded:
            return                      # the first show reads the case
        self._list.load()
        self._updateConstructEntry()
        self._ensureBoundaryActions()
        self._ensureCadPanel()
        # The pairs the load brought, and their section open on them.
        self._ensureInterfacePairPanel()
        self._refreshBoundaries()
        self._updateNextStepAvailable()

    def _reloadFromDatabase(self):
        """One authoritative rebuild of the tree and the scene.

        The single place an import refreshes what is on screen, so the tree,
        the actors and the database cannot disagree about what was imported.
        """
        # DP-6099. The scene first: each row's swatch and each body's show /
        # hide button wire to the actors that exist when the row is built,
        # and built first they wired to the actors this rebuild replaced.
        self._geometryManager.load()
        self._list.load()
        # DP-6100. The farfield is sized from the model's extent, which an
        # import, a split or a removal has just changed.
        if self._farfieldActors or self._widget.isVisible():
            self._showFarfieldOverlay(True)
        self._updateConstructEntry()
        # An import may have brought the first solid model into the case, and
        # the deflection controls exist only while there is one to re-facet.
        self._ensureCadPanel()
        # Plan 37 UF1 (DP-1024). The boundary operations match tree rows
        # against the patch manifest they read. Read only when the page
        # loaded, that list knew nothing of what an import, a split dialog or
        # a re-tessellate had just written, so Rename on a new row opened
        # nothing. Every rebuild of the tree re-reads it too.
        self._refreshBoundaries()
        self._updateNextStepAvailable()

    def _refreshBoundaries(self):
        if self._constructDialog is not None:
            self._constructDialog.panel.refresh()
        if self._boundaries is not None:
            self._boundaries.refresh()

    def _addVolume(self, gId):
        db = app.facadeClient.checkout()
        if not db.hasElement('geometry', gId):
            # The id the dialog reported is not in the case any more: another
            # commit landed, or the merge re-keyed it. Read the case back
            # rather than dereferencing a row that is not there.
            self._reloadGeometry()
            return
        volume = db.getElement('geometry',  gId)
        surfaces = db.getElements('geometry', lambda i, e: e['volume'] == gId)
        if any(self._holdsActor(key) for key in (gId, *surfaces)):
            # DP-662. The dialog's commit refreshed the project before its
            # `accepted` reached us, and that refresh already read these rows
            # back; adding them again raised KeyError in the actor manager
            # and listed the shape twice. Read the case back instead.
            self._reloadGeometry()
            return
        self._addGeometry(gId, volume)

        for surfaceId in surfaces:
            self._addGeometry(surfaceId, surfaces[surfaceId], volume)

    def _addSurface(self, gId):
        db = app.facadeClient.checkout()
        if not db.hasElement('geometry', gId):
            self._reloadGeometry()
            return
        surface = db.getElement('geometry',  gId)
        if self._holdsActor(gId):
            self._reloadGeometry()
            return
        self._addGeometry(gId, surface, surface.value('volume'))

    def _holdsActor(self, gId) -> bool:
        if self._geometryManager is None:
            return False
        try:
            return self._geometryManager.actorInfo(gId) is not None
        except KeyError:
            return False

    def _reloadGeometry(self):
        """Rebuild the list and the actors from what the case actually holds."""
        if self._geometryManager is not None:
            self._geometryManager.load()
        self._list.load()
        self._refreshBoundaries()
        self._updateNextStepAvailable()

    def _addGeometry(self, gId, geometry, volume=None):
        self._geometryManager.addGeometry(gId, geometry, volume)
        self._list.add(gId, geometry)
        self._updateNextStepAvailable()

    def _surfacesEdited(self, gIds):
        """Read back every surface the edit dialog touched.

        A name lives in five places on screen - the tree row, the actor, the
        display-control row, the parts overlay and the Boundaries row - and
        one store behind each pair. `geometry.rename` moves both stores;
        this moves all five readers. It used to move the tree row alone, and
        the actor only for a surface that belonged to a volume, so renaming
        an imported surface in the edit dialog changed one label out of five.
        """
        db = app.facadeClient.checkout()
        for gId, surface in db.getElements(
                'geometry', lambda i, e: i in gIds).items():
            self._list.update(gId, surface)
            self._geometryManager.renameGeometry(gId, surface.value('name'))
            if surface.value('volume') is not None:
                self._geometryManager.updateIndependentSurface(gId, surface)
        if self._boundaries is not None:
            # The rows here come from the patch manifest the rename rewrote.
            self._boundaries.refresh()
        # R47/R145. Next went grey when the first Edit Surface dialog opened
        # and stayed grey through five renames; only leaving the page and
        # coming back brought it back. Re-assert it here, where the edit is
        # known to have landed.
        self._updateNextStepAvailable()

    def _enableStep(self):
        # self._ui.geometryList.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self._ui.geometryButtons.setEnabled(True)
        if self._toolLinks is not None:
            self._toolLinks.setEnabled(True)
        if self._boundaries is not None:
            self._boundaries.setEnabled(True)
            self._boundaries.setLocked(False)
        # The farfield entry has a condition of its own (an engine chosen).
        self._updateFarfieldEntry()
        self._updateAddEntry()
        if self._lockBanner is not None:
            self._lockBanner.setVisible(False)
        section = self.gmshSection()
        if section is not None:
            section.setEnabled(True)

    def _disableStep(self):
        # self._ui.geometryList.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self._ui.geometryButtons.setEnabled(False)
        if self._toolLinks is not None:
            self._toolLinks.setEnabled(False)
        if self._boundaries is not None:
            self._boundaries.setEnabled(False)
            # DP-6096. The actions are also on the list's right-click menu,
            # which the disabled widget does not reach.
            self._boundaries.setLocked(True)
        section = self.gmshSection()
        if section is not None:
            section.setEnabled(False)
        # DP-B3. The banner stays enabled while the step is locked: it is the
        # page saying it is locked.
        self.refreshLockBanner(locked=True)

    def lockReason(self) -> str:
        """DP-6730. Why the page is locked, in one sentence: the step that
        holds the geometry and what unlocking it does."""
        manager = _stepManager()
        held = getattr(manager, 'geometryLockTask', None)
        task = held() if callable(held) else None
        if task and task != 'setup.geometry':
            return self.tr(
                'Locked by {0}: that step has run from this geometry, so '
                'the surfaces cannot be changed. The padlock on that '
                'step\'s tab unlocks it and discards what was made from '
                'it.').format(_taskTitle(task))
        return self.tr(
            'Locked: this geometry has been prepared, so its surfaces cannot '
            'be changed. The padlock on this step\'s tab unlocks it and '
            'discards what was made from it.')

    def refreshLockBanner(self, locked=None) -> None:
        """DP-6732. The banner offers the unlock for a finished step only:
        a page shut because something is running says so and offers
        nothing (unlocking would discard results mid-run)."""
        banner = self._lockBanner
        if banner is None:
            return
        if not (self._locked if locked is None else locked):
            banner.setVisible(False)
            return
        manager = _stepManager()
        job = getattr(manager, 'stepHeldByJob', None)
        running = bool(job()) if callable(job) else False
        indicator = banner.findChild(QLabel, 'geometryLockedIndicator')
        reason = banner.findChild(QLabel, 'geometryLockedReason')
        if indicator is not None:
            indicator.setText(self.tr('Busy') if running
                              else self.tr('Locked'))
        if reason is not None:
            reason.setText(
                self.tr('The geometry cannot be changed while a job is '
                        'running.') if running else self.lockReason())
        banner.setVisible(True)

    def unload(self):
        """DP-6731. ``StepPage.unload`` forgets the lock; the controls the lock
        shut are opened with it, so flag and controls agree until the window
        applies the lock again.

        DP-6982. The Build solid window belongs to the closing case (its
        work folder is the case's): it closes with it, and the next case
        builds its own. Left open it kept the window from quitting."""
        super().unload()
        self._enableStep()
        if self._setupSheet is not None:
            # It shows the closing case's data (DP-6668).
            self._setupSheet.reject()
        dialog, self._constructDialog = self._constructDialog, None
        if dialog is not None:
            try:
                dialog.panel.closeSession()
            except Exception:                                # noqa: BLE001
                logging.getLogger(__name__).exception(
                    'the Build solid session did not close')
            dialog.close()
            dialog.deleteLater()

    def _lockedDialogNote(self, dialog) -> None:
        """DP-6733. A read-only editor says why, and offers the unlock, as a
        double-click on a locked row does."""
        note = getattr(dialog, 'showLockedNote', None)
        if callable(note):
            note(self.lockReason(), self._unlockFromDialog(dialog))

    def _unlockFromDialog(self, dialog):
        def unlock():
            dialog.reject()
            self._editLockedGeometry()
        return unlock

    def _clear(self):
        self._list.clear()

    def _newVolumeDialog(self):
        dialog = VolumeDialog(self._widget, self._ui.renderingView)
        if self._locked or not self._ui.geometryButtons.isEnabled():
            dialog.disableEdit()
            self._lockedDialogNote(dialog)

        dialog.finished.connect(self._restoreActors)

        return dialog

    def _backupActor(self, actorInfo):
        # DP-6089. A row the scene does not draw (yet) has nothing to dim;
        # the editor still opens on it.
        if actorInfo is None:
            return
        self._actorsBackup.append((actorInfo, actorInfo.properties().opacity))
        actorInfo.setOpacity(0.1)

    def _restoreActors(self):
        for actorInfo, opacity in self._actorsBackup:
            actorInfo.setOpacity(opacity)

        self._actorsBackup.clear()
