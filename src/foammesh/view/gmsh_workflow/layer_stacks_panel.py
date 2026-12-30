"""Layers per patch (Plan 41 GN10, M-34/M-35).

One row per patch that grows its own stack: layer count, first height, ratio,
total, elements per layer and quads.  A patch with no row keeps the stack
above.  Rows are ``gmsh.boundary_layers.stacks``.  *Preview layers* draws the
ghost prisms (``core/gmsh/layer_preview``) of the rows in the viewport.

Adoptable by a task page (``pending_patch``/``dirtyChanged``/``reload``).
"""
from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox, QHeaderView, QPushButton, QTableWidget,
    QTableWidgetItem, QVBoxLayout, QWidget)

from foammesh.core import display_unit
from foammesh.core.gmsh import layers as stack_layers
from foammesh.core.layer_patterns import renamed_rows
from foammesh.core.quantities import count_text, names_text
from foammesh.view.widgets.row_buttons import offer_with_row
from foammesh.view.workflow_controls.length_box import (
    LengthItemDelegate, length_header, mark_length_item, mark_number_item,
)
from foammesh.view.workflow_controls.list_edits import StoredListEdit
from foammesh.view.widgets.answer_label import AnswerLabel
from widgets.fit_to_text import FlowLayout
from widgets.typed_number import read_number

FIELD_ID = 'gmsh.boundary_layers.stacks'
#: DP-1344 (UXB1) retitled the layer switch ``gmsh.boundary_layers.quads``
#: from the dictionary word "Quads"; a stack's own switch is the same
#: setting per patch and carries the same name (DP-162).
COLUMNS = (('patch', 'Patch'), ('layerCount', 'Layers'),
           ('firstHeight', 'First height'), ('ratio', 'Ratio'),
           ('totalThickness', 'Total'), ('elementsPerLayer', 'Elements/layer'),
           ('quads', 'Prism and brick layer cells'), ('enabled', 'On'))
_NUMBERS = {'layerCount': int, 'firstHeight': float, 'ratio': float,
            'totalThickness': float, 'elementsPerLayer': int}
_FLAGS = ('quads', 'enabled')
#: UXB3c. The columns that hold a length in model units.
_LENGTHS = ('firstHeight', 'totalThickness')


class LayerStacksPanel(StoredListEdit, QWidget):
    """Edits ``gmsh.boundaryLayers.stacks``; adoptable by a task page."""

    #: The settings edited here (the command palette finds them by it).
    edited_fields = (FIELD_ID,)

    LENGTH_SETTINGS = _LENGTHS
    ROWS_HAVE_NAMES = False

    dirtyChanged = Signal(bool)

    def __init__(self, client, page=None, parent=None):
        super().__init__(parent)
        self._client = client
        self._page = page
        self._embedded = False
        self._rows: list = []
        self._dirty = False
        self._filling = False
        self._ghosts: list = []
        self._walls = (None, {})     # what the preview last asked the model
        self.setObjectName('gmshLayerStacks')
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self._table = QTableWidget(0, len(COLUMNS), self)
        self._table.setObjectName('gmshLayerStacksTable')
        self._table.setAccessibleName(self.tr('Layers per patch'))
        # Plan 33 section 6 check 1: what the table means is said on the
        # table, not as a paragraph standing in the settings column.
        explanation = self.tr(
            'A patch with a row grows that stack; every other patch keeps '
            'the stack above. Patches whose stacks differ may not touch.')
        self._table.setToolTip(explanation)
        self._table.setAccessibleDescription(explanation)
        self._table.setHorizontalHeaderLabels(self._headers())
        delegate = LengthItemDelegate(self._table, minimum=0.0)
        for column, (key, _label) in enumerate(COLUMNS):
            if key in _NUMBERS:
                self._table.setItemDelegateForColumn(column, delegate)
        display_unit.subscribe(self._on_display_unit)
        self._table.verticalHeader().setVisible(False)
        self._table.horizontalHeader().setSectionResizeMode(
            QHeaderView.ResizeMode.ResizeToContents)
        self._table.setMinimumHeight(90)
        # DP-9154. Scrolled sideways the Patch column is out of sight, so the
        # patch names stand beside the rows meanwhile.
        self._table.horizontalScrollBar().valueChanged.connect(
            self._namesBeside)
        self._table.itemChanged.connect(self._onItemChanged)
        self._table.currentCellChanged.connect(
            lambda *_: self._offerRemove())
        layout.addWidget(self._table)
        # DP-573: a row of controls wraps rather than standing wider than
        # the settings column (the compact column is 314 px).
        buttons = FlowLayout()
        self._add = QPushButton(self.tr('Add stack'), self)
        self._add.setObjectName('gmshLayerStackAdd')
        self._add.clicked.connect(lambda *_: self.addRow())
        self._remove = QPushButton(self.tr('Remove stack'), self)
        self._remove.setObjectName('gmshLayerStackRemove')
        self._remove.clicked.connect(self.removeSelected)
        self._preview = QCheckBox(self.tr('Preview layers'), self)
        self._preview.setObjectName('gmshLayerStackPreview')
        self._preview.setToolTip(self.tr(
            'Draw the layers of the stacks on the model, before meshing'))
        self._preview.toggled.connect(self.showPreview)
        for w in (self._add, self._remove, self._preview):
            buttons.addWidget(w)
        layout.addLayout(buttons)
        self._status = AnswerLabel(self)
        self._status.setObjectName('gmshLayerStackStatus')
        layout.addWidget(self._status)
        self.reload()
        # The local API reaches this panel through the case session.
        self._api = LayerStacksApi(self)
        self.registerApi()

    # -- the local API ------------------------------------------------------ #

    def api(self):
        return self._api

    def registerApi(self) -> bool:
        """Tell the case session this panel is in a window (idempotent)."""
        from foammesh.core.facade.plan48 import ag_gmsh_routes
        return ag_gmsh_routes.attach(
            self, ag_gmsh_routes.LAYER_STACKS_ATTRIBUTE, self._api,
            self._client)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self.registerApi()

    def previewShown(self) -> bool:
        return self._preview.isChecked()

    def drawnCount(self) -> int:
        """How many ghost prisms the preview has in the viewport."""
        return len(self._ghosts)

    # -- state -------------------------------------------------------------- #

    def _headers(self) -> list:
        return [length_header(self.tr(label)) if key in _LENGTHS
                else self.tr(label) for key, label in COLUMNS]

    def _on_display_unit(self) -> None:
        """The display unit changed: same stored heights, new words."""
        try:
            self._table.setHorizontalHeaderLabels(self._headers())
            self._table.viewport().update()
        except RuntimeError:
            pass

    def setEmbedded(self, embedded: bool = True) -> None:
        self._embedded = bool(embedded)

    @property
    def is_dirty(self) -> bool:
        return self._dirty

    def rows(self) -> list:
        return [dict(r) for r in self._rows]

    def status(self) -> str:
        return self._status.text()

    def pending_patch(self) -> dict:
        if not self._dirty:
            return {}
        return {FIELD_ID: stack_layers.stacks_to_text(self._editedRows())}

    def forgetCase(self) -> None:
        self._status.setText('')        # DP-7933: said of the closed case

    def reload(self, *, discard_pending: bool = True) -> None:
        if discard_pending:
            self._dirty = False
            self._rows = self._read_stored()
            self._editsStart(self._rows)
        self._fill()
        self.dirtyChanged.emit(self._dirty)

    def revert(self) -> None:
        self.reload(discard_pending=True)

    def _read_stored(self) -> list:
        try:
            raw = self._client.field_values((FIELD_ID,)).get(FIELD_ID)
            return stack_layers.stacks_from_text(getattr(raw, 'value', raw))
        except stack_layers.LayerError as error:
            self._status.setText(display_unit.in_text(error))
        except Exception:                                # noqa: BLE001
            pass
        return []

    def rowName(self, row) -> str:
        return str(row.get('patch') or '').strip()

    def _storedNow(self, sent=None):
        try:
            raw = sent[FIELD_ID] if sent else self._client.field_values(
                (FIELD_ID,)).get(FIELD_ID)
            return stack_layers.stacks_from_text(raw)
        except Exception:                                # noqa: BLE001
            return None

    def followNewNames(self, names: dict) -> None:
        """DP-8377. Rows not stored yet go by the new names of their
        surfaces. The stored rows took them too, so what was read does."""
        if not self._dirty:
            return
        for rows in {id(rows): rows for rows in (
                self._rows, self._edit_shown, self._edit_base)}.values():
            if rows:
                rows[:] = renamed_rows(rows, names)
        self._fill()

    # -- editing ------------------------------------------------------------ #

    def _patchNames(self) -> list:
        try:
            # DP-7873. A surface inside the model is not proposed.
            inside = getattr(self._page, 'insideWords', dict)()
            names = [name for name, _cat in self._page.preparedPatches()
                     if name not in inside]
        except Exception:                                # noqa: BLE001
            return []
        # DP-8085. The walls ticked above come first.
        ticked = self._tickedWalls()
        return sorted(names, key=lambda name: name not in ticked)

    def _tickedWalls(self) -> set:
        """The patches the page above grows layers on."""
        read = getattr(self._page, 'layeredWalls', tuple)
        try:
            return set(read())
        except Exception:                                # noqa: BLE001
            return set()

    def addRow(self, patch: str = '') -> dict:
        if not patch:
            taken = {r.get('patch') for r in self._rows}
            free = [n for n in self._patchNames() if n not in taken]
            patch = free[0] if free else ''
        row = {'patch': patch, 'enabled': True}
        self._rows.append(row)
        self._changed()
        return row

    def removeSelected(self) -> None:
        row = self._table.currentRow()
        if 0 <= row < len(self._rows):
            del self._rows[row]
            self._changed()

    def _offerRemove(self) -> None:
        """DP-8988. With no row chosen the button did nothing, unsaid."""
        chosen = 0 <= self._table.currentRow() < len(self._rows)
        offer_with_row(self._remove, chosen)

    def _changed(self) -> None:
        self._dirty = True
        self.dirtyChanged.emit(True)
        self._fill()
        self._check()

    def derived(self) -> tuple:
        """The rows as the derivation reads them; raises ``LayerError``.

        DP-7923. What a row leaves out is the page's stack, as in the run.
        """
        inherited = getattr(self._page, 'derivedStacks', None)
        if callable(inherited):
            stacks = inherited(self._rows)
            if stacks is not None:
                return stacks
        base = {'mode': 'first_and_ratio', 'layerCount': 3,
                'firstHeight': 0.001, 'ratio': 1.2, 'totalThickness': 0.0,
                'elementsPerLayer': 1, 'quads': True}
        return stack_layers._derive_stacks(self._rows, base, [], None)

    def followPage(self) -> None:
        """The page's stack changed, and with it what the rows leave out."""
        if self._rows:
            self._check()
        elif self._preview.isChecked():
            self.showPreview(True)

    def _check(self) -> None:
        try:
            stacks = self.derived()
        except stack_layers.LayerError as error:
            self._status.setText(display_unit.in_text(error))
            return
        self._say(stacks)
        if self._preview.isChecked():
            self.showPreview(True)

    def _say(self, stacks, note: str = '') -> None:
        said = count_text(len(stacks), self.tr('layer stack')) + self.tr(
            ' on.') if stacks or not note else ''
        self._status.setText(' '.join(filter(None, (said, note))))

    def _fill(self) -> None:
        self._filling = True
        try:
            self._table.setRowCount(len(self._rows))
            for r, row in enumerate(self._rows):
                for c, (key, _label) in enumerate(COLUMNS):
                    if key in _FLAGS:
                        item = QTableWidgetItem()
                        item.setFlags(Qt.ItemFlag.ItemIsUserCheckable
                                      | Qt.ItemFlag.ItemIsEnabled)
                        on = row.get(key, key == 'enabled')
                        item.setCheckState(Qt.CheckState.Checked if on
                                           else Qt.CheckState.Unchecked)
                    else:
                        value = row.get(key, '')
                        if value in (None, ''):
                            text = ''
                        elif isinstance(value, float):
                            text = f'{value:.15g}'      # what an edit starts from
                        else:
                            text = str(value)
                        item = QTableWidgetItem(text)
                        if key in _LENGTHS:
                            mark_length_item(item, unset_text=self.tr(
                                'Not set'))
                        elif key in _NUMBERS:
                            mark_number_item(item,
                                             whole=_NUMBERS[key] is int)
                    self._table.setItem(r, c, item)
            self._namesBeside(self._table.horizontalScrollBar().value())
        finally:
            self._filling = False
        self._offerRemove()

    def _namesBeside(self, scrolled: int) -> None:
        header = self._table.verticalHeader()
        if scrolled > 0:
            self._table.setVerticalHeaderLabels(
                [str(row.get('patch') or '') for row in self._rows])
        header.setVisible(scrolled > 0)

    def _onItemChanged(self, item) -> None:
        if self._filling or not 0 <= item.row() < len(self._rows):
            return
        row = self._rows[item.row()]
        key = COLUMNS[item.column()][0]
        if key in _FLAGS:
            row[key] = item.checkState() == Qt.CheckState.Checked
        elif key == 'patch':
            row[key] = item.text().strip()
        else:
            text = item.text().strip()
            if not text:
                row.pop(key, None)
            else:
                try:
                    number = read_number(text, _NUMBERS[key] is int)
                except ValueError as error:                     # DP-8953
                    self._status.setText(str(error))
                    self._fill()
                    return
                row[key] = number
        self._dirty = True
        self.dirtyChanged.emit(True)
        self._check()

    # -- ghost prisms ------------------------------------------------------- #

    def showPreview(self, on: bool = True) -> int:
        """Draw (or clear) the ghost shells; returns how many were drawn."""
        self.clearPreview()
        try:
            stacks = self.derived()
        except stack_layers.LayerError:
            return 0
        if not on:
            if self._status.text():
                self._say(stacks) if stacks else self._status.setText('')
            return 0
        drawn = stacks + self._pageStacks()
        if not drawn:
            self._say((), self.tr(
                'No wall grows layers. Turn layers on, or add a stack.'))
            return 0
        from foammesh.app import app
        window = getattr(app, 'window', None)
        manager = getattr(window, 'geometryManager', None)
        display = getattr(window, 'displayControl', None)
        if manager is None or display is None or self._page is None:
            return 0
        surfaces = {}
        for name, (gid, _uuid) in self._page.preparedIdentity().items():
            try:
                surfaces[name] = manager.polyData(gid)
            except KeyError:
                continue             # not in the view
        walls = self._wallsFacingOut(
            [stack['patch'] for stack in drawn], surfaces)
        missing = [], []
        for stack in drawn:
            name = stack['patch']
            if walls.get(name) is None:
                missing[name in surfaces].append(name)
                continue
            actor = self._ghostActor(walls[name], stack)
            display.addOverlay(actor)
            self._ghosts.append(actor)
        note = ' '.join(
            said.format(names_text(names)) for names, said in zip(missing, (
                self.tr('Not previewed, not in the view: {0}.'),
                self.tr('Not previewed, no single side to grow into: {0}.')))
            if names)
        if stacks:
            self._say(stacks, note)
        else:
            self._status.setText(' '.join(filter(None, (self.tr(
                'Layers drawn on {0}.').format(count_text(
                    len(self._ghosts), self.tr('wall'))), note))))
        return len(self._ghosts)

    def _pageStacks(self) -> tuple:
        """DP-9328. The walls of the page with no row of their own, each
        with the page's stack, as the run grows them."""
        enabled = 'gmsh.boundary_layers.enabled'
        read = getattr(self._page, 'storedOrTyped', None)
        editor = getattr(self._page, '_editors', {}).get(enabled)
        value = (editor.value() if editor is not None
                 else read(enabled) if callable(read) else False)
        inherited = getattr(self._page, 'derivedStacks', None)
        if str(value).lower() != 'true' or not callable(inherited):
            return ()
        rows = [{'patch': name} for name in sorted(
            self._tickedWalls()
            - {row.get('patch') for row in self._rows
               if row.get('enabled', True)})]
        try:
            return tuple(inherited(rows) or ()) if rows else ()
        except stack_layers.LayerError:
            return ()

    def _wallsFacingOut(self, patches, surfaces: dict) -> dict:
        """Patch -> its ``(points, triangles)`` facing out of the cells.

        DP-8085. Which side that is, is asked of the prepared bodies, as the
        run asks them. Kept until the geometry or the choice changes: a
        typed height asks nothing again.
        """
        from foammesh.core.gmsh import layer_preview

        page = self._page
        manifest = getattr(page, 'preparedGroupManifest', dict)()
        regions = getattr(page, 'preparedRegions', list)()
        records = [row for row in manifest.get('regions') or ()
                   if isinstance(row, dict)]
        left_out = {
            str(row.get('display_name') or row.get('solver_name') or '').strip()
            for row in records if not row.get('included', True)}
        inside = getattr(page, 'insideWords', dict)()
        bodies: dict = {}
        for label, names in regions or [('', list(surfaces))]:
            bodies.setdefault(label, []).extend(
                name for name in names
                if name in surfaces and name not in inside)
        farfield = 'gmsh.describe_geometry.enabled'
        around = self._client.field_values((farfield,)).get(farfield)
        around = str(getattr(around, 'value', around)).lower() == 'true'
        layered = self._tickedWalls() | set(patches)
        key = (tuple(patches), sorted(layered), sorted(left_out), around,
               {label: tuple(names) for label, names in bodies.items()},
               {name: (id(data), data.GetMTime())
                for name, data in surfaces.items()})
        if key == self._walls[0]:
            return self._walls[1]
        model = layer_preview.ModelBodies(
            {label: [surfaces[name] for name in names]
             for label, names in bodies.items() if names},
            left_out=left_out, outside=around)
        owners: dict = {}
        for label, names in bodies.items():
            for name in names:
                owners.setdefault(name, []).append(label)
        found = {}
        for patch in patches:
            if patch in surfaces:
                growing = {owners[name][0] for name in layered - {patch}
                           if len(owners.get(name, ())) == 1}
                found[patch] = model.facing_out(surfaces[patch], growing)
        self._walls = (key, found)
        return found

    @staticmethod
    def _ghostActor(wall, stack):
        import numpy as np
        import vtk
        from vtk.util.numpy_support import numpy_to_vtk, numpy_to_vtkIdTypeArray

        from foammesh.core.gmsh import layer_preview

        points, triangles = wall
        shells = layer_preview.offset_shells(
            points, triangles, [layer_preview.reach(stack)])
        out = vtk.vtkPolyData()
        pts = vtk.vtkPoints()
        pts.SetData(numpy_to_vtk(
            np.ascontiguousarray(shells[-1][1]), deep=True))
        out.SetPoints(pts)
        cells = vtk.vtkCellArray()
        cells.SetCells(len(triangles), numpy_to_vtkIdTypeArray(
            np.insert(triangles, 0, 3, axis=1).astype(np.int64).ravel(),
            deep=True))
        out.SetPolys(cells)
        mapper = vtk.vtkPolyDataMapper()
        mapper.SetInputData(out)
        # The layers lie inside the walls: drawn in front, or a mesh hides them.
        mapper.SetRelativeCoincidentTopologyPolygonOffsetParameters(0, -66000)
        mapper.SetRelativeCoincidentTopologyLineOffsetParameters(0, -66000)
        actor = vtk.vtkActor()
        actor.SetMapper(mapper)
        # DP-9328. Orange with its edges, to be told from the model.
        actor.GetProperty().SetColor(1.0, 0.6, 0.1)
        actor.GetProperty().SetOpacity(0.6)
        actor.GetProperty().SetEdgeVisibility(True)
        actor.GetProperty().SetEdgeColor(1.0, 0.75, 0.3)
        actor.PickableOff()
        return actor

    def clearPreview(self) -> None:
        if not self._ghosts:
            return
        from foammesh.app import app
        display = getattr(getattr(app, 'window', None), 'displayControl', None)
        for actor in self._ghosts:
            try:
                display.removeOverlay(actor)
            except Exception:                            # noqa: BLE001
                pass
        self._ghosts = []


class LayerStacksApi:
    """What the Layers per patch panel does for the local API.

    Methods run on the GUI thread; ``core/facade/plan48/ag_gmsh_routes.py``
    calls them.
    """

    def __init__(self, panel):
        self._panel = panel

    def _read(self) -> dict:
        panel = self._panel
        return {'rows': panel.rows(), 'status': panel.status(),
                'dirty': panel.is_dirty, 'preview': panel.previewShown(),
                'drawn': panel.drawnCount()}

    def state(self) -> dict:
        from foammesh.core.facade.plan48.ag_gmsh_routes import on_gui
        return on_gui(self._read)

    def set_preview(self, shown: bool) -> dict:
        """Tick or clear Preview layers, as a click on the box does."""
        from foammesh.core.facade.plan48.ag_gmsh_routes import on_gui

        def run():
            self._panel._preview.setChecked(bool(shown))
            answer = self._read()
            return {'shown': answer['preview'], 'drawn': answer['drawn'],
                    'status': answer['status']}
        return on_gui(run)
