"""The form of the Gmsh tool dock (Plan 48 GM11b).

One panel in the rail's popover.  Every control calls a method of
:class:`~foammesh.view.gmsh_tools.dock.GmshToolDock`, so the form and the
keys and the local API run the same code.  A control that opens a panel that
lives elsewhere is a link: *links* maps the tool id to a callable that
brings it forward.  Plan 48 DK: the Entities, Visibility and display and
Plugin views panels are *hosted* here -- the Gmsh pages mount their panel in
the section of the same key (:meth:`mountHosted`), closed until asked for;
the Model buttons open the section.

DP-6604. The dock opens as a short list: every group is a fold, closed at
first except Model, and a hosted section is drawn only while it is open (the
Model buttons and keys open it, its title tick closes it), so no empty box
sits in the list.  The plane offset of Place points is labelled.
"""

from __future__ import annotations

import re
import weakref

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QGroupBox, QHBoxLayout,
    QLabel, QPushButton, QScrollArea, QVBoxLayout, QWidget,
)

from foammesh.view.gmsh_tools import point_placement as placing
from foammesh.view.theming.metrics import (
    CompactDoubleSpinBox, FORM_MARGIN, GAP, GAP_TIGHT,
)
from foammesh.view.widgets.answer_label import AnswerLabel
from foammesh.view.widgets.folder_header import FolderHeader
from foammesh.view.workflow_controls.length_box import (
    ModelLengthBox, length_cell)

#: The hosted sections, in the order they are drawn: ``(key, title)``.
HOSTED = (
    ('entities', 'Entities'),
    ('visibility', 'Visibility and display'),
    ('plugin_views', 'Plugin views'),
)

#: DP-6604. The folds of the dock by the name the local API gives them, and
#: the group each one is.  Model is the one open at first.
FOLDS = {
    'model': 'gmshToolsModel',
    'bounding_boxes': 'gmshToolsBoxes',
    'place_points': 'gmshToolsPlacement',
    'previews': 'gmshToolsPreviews',
    'partitions': 'gmshToolsPartitions',
}
OPEN_AT_FIRST = ('model',)
#: DP-6604 (live). A fold of the dock is drawn as its title line: no group
#: card. The rule names the fold itself, so a group box inside a panel the
#: fold holds keeps its own card.
FOLD_PROPERTY = 'gmshToolsFold'
#: The height the dock opens at must stay under this, with nothing to scroll
#: (the rail popover's viewport was 476 px in the live capture).
OPEN_HEIGHT_LIMIT = 476


def fold_key(title: str) -> str:
    """The API name of a registered panel's fold: its title without the
    bracketed part, in lower case with underscores ("Remesh surface (CVT)" is
    ``remesh_surface``)."""
    text = re.sub(r'\(.*?\)', '', str(title)).strip().lower()
    return re.sub(r'[^a-z0-9]+', '_', text).strip('_')


def _scrollTo(scroll, box) -> None:
    if scroll is None or box is None:
        return
    try:
        scroll.ensureWidgetVisible(box, 0, 8)
    except RuntimeError:
        pass                                       # the section has gone


class GmshToolsPanel(QWidget):
    """Entities, display, bounding boxes, previews, placement and colours."""

    def __init__(self, dock, links=None, parent=None):
        super().__init__(parent)
        self._dock = dock
        self._links = dict(links or {})
        self._building = True
        #: DP-6604. ``key -> (header, body)`` of every fold.
        self._folds: dict = {}
        self.setObjectName('gmshToolsPanel')
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(GAP)

        layout.addWidget(self._linksGroup())
        self._hosted: dict = {}
        self._sections: dict = {}
        for key, title in HOSTED:
            layout.addWidget(self._section(key, self.tr(title)))
        layout.addWidget(self._boxesGroup())
        layout.addWidget(self._placementGroup())
        layout.addWidget(self._previewGroup())
        layout.addWidget(self._partitionGroup())
        self._status = AnswerLabel(self)
        self._status.setObjectName('gmshToolsStatus')
        self._status.setWordWrap(True)
        layout.addWidget(self._status)
        layout.addStretch(1)
        self._building = False
        dock.listeners.append(self.refresh)
        self.refresh()

    def addPanel(self, title: str, widget) -> QGroupBox:
        """A registered panel, in a group of its own before the status."""
        box, inner = self._group(title, 'gmshToolsPanel_' + (
            widget.objectName() or title.replace(' ', '_')),
            fold=fold_key(title))
        inner.addWidget(widget)
        layout = self.layout()
        layout.insertWidget(max(0, layout.count() - 2), box)
        return box

    # -- hosted panels (Plan 48 DK) ---------------------------------------- #

    def _section(self, key: str, title: str) -> QGroupBox:
        """A closed, checkable section a page fills with its panel."""
        box = QGroupBox(title, self)
        box.setObjectName('gmshToolsHost_' + key)
        box.setCheckable(True)
        box.setChecked(False)
        outer = QVBoxLayout(box)
        outer.setContentsMargins(FORM_MARGIN, FORM_MARGIN, FORM_MARGIN, FORM_MARGIN)
        body = QWidget(box)
        body.setObjectName('gmshToolsHostBody_' + key)
        QVBoxLayout(body).setContentsMargins(0, 0, 0, 0)
        body.setVisible(False)
        outer.addWidget(body)
        box.toggled.connect(body.setVisible)
        # DP-6604. A closed section is not drawn: the Model buttons open it,
        # its title tick closes it, so the list holds no empty box.
        box.toggled.connect(lambda on, k=key: self._showHost(k))
        box.setVisible(False)
        self._sections[key] = (box, body)
        return box

    def _showHost(self, key: str) -> None:
        box, _body = self._sections[key]
        box.setVisible(box.isChecked() and key in self._hosted)

    def mountHosted(self, key: str, widget) -> bool:
        """Put *widget* in the section *key*; a panel held before is released.

        The section stays closed (as the closed tier it replaces was) and is
        shown from now on.  False for an unknown key.
        """
        if key not in self._sections:
            return False
        box, body = self._sections[key]
        self.unmountHosted(key, self._hosted.get(key))
        widget.setParent(body)
        body.layout().addWidget(widget)
        widget.setVisible(True)
        self._hosted[key] = widget
        self._showHost(key)
        return True

    def unmountHosted(self, key: str, widget) -> None:
        """Release *widget* when it is the one held in *key*."""
        if widget is None or key not in self._sections:
            return
        box, _body = self._sections[key]
        try:
            if widget is self._hosted.get(key):
                del self._hosted[key]
                box.setVisible(False)
                box.setChecked(False)
            widget.setParent(None)
            widget.deleteLater()
        except RuntimeError:
            pass                                   # already gone

    def hosted(self, key: str):
        """The panel held in section *key*, or ``None``."""
        widget = self._hosted.get(key)
        try:
            if widget is not None:
                widget.objectName()
        except RuntimeError:
            self._hosted.pop(key, None)
            return None
        return widget

    def waitsForPick(self) -> bool:
        """DP-8837. The Entities section has a pick open: its clicks are made
        in the view, and the panel stays for them. DP-9320: so does placing
        points."""
        placement = getattr(getattr(self, '_dock', None), 'placement', None)
        if placement is not None and placement.active():
            return True
        panel = self.hosted('entities')
        return panel is not None and panel.pickIsOpen()

    def showSection(self, key: str) -> bool:
        """Open section *key* and scroll it into view; False when empty."""
        if self.hosted(key) is None:
            return False
        box, _body = self._sections[key]
        box.setChecked(True)
        scroll = self.parentWidget()
        while scroll is not None and not isinstance(scroll, QScrollArea):
            scroll = scroll.parentWidget()
        if scroll is not None:
            # Weakly: Qt keeps the call of a context deleted before it.
            view, shown = weakref.ref(scroll), weakref.ref(box)
            QTimer.singleShot(0, scroll, lambda: _scrollTo(view(), shown()))
        return True

    def hideSection(self, key: str) -> None:
        if key in self._sections:
            self._sections[key][0].setChecked(False)

    def sectionOpen(self, key: str) -> bool:
        return key in self._sections and self._sections[key][0].isChecked()

    # -- groups ------------------------------------------------------------ #

    def _group(self, title: str, name: str, fold: str = '') -> tuple:
        """A group whose title is a fold (DP-6604): closed at first unless it
        is one of :data:`OPEN_AT_FIRST`.  Returns the group and the layout of
        its body."""
        box = QGroupBox(self)
        box.setObjectName(name)
        # DP-6604 (live 2026-12-04): a closed fold was a 64 px card (the
        # group border, 8 px of padding above and below and the margins
        # round its title). A fold is its title line, with the body under
        # it while open: no card round it.
        box.setProperty(FOLD_PROPERTY, True)
        outer = QVBoxLayout(box)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(GAP_TIGHT)
        key = fold or next((k for k, n in FOLDS.items() if n == name), name)
        header = FolderHeader(title, box)
        header.setObjectName(name + 'Fold')
        header.setAccessibleName(title)
        header.setProperty('foammeshFoldTitle', title)
        # A section of the dock may open closed (FolderHeader opens open);
        # the reason is here: the dock opens as a short list (DP-6604).
        header.setProperty('foammeshSectionFold', True)
        outer.addWidget(header)
        body = QWidget(box)
        body.setObjectName(name + 'Body')
        inner = QVBoxLayout(body)
        inner.setContentsMargins(0, 0, 0, GAP_TIGHT)
        inner.setSpacing(GAP_TIGHT)
        outer.addWidget(body)
        header.setChecked(key in OPEN_AT_FIRST)
        header.setContents(body)
        self._folds[key] = (header, body)
        return box, inner

    # -- folds (DP-6604) ---------------------------------------------------- #

    def folds(self) -> dict:
        """Which folds of the dock are open, by API name."""
        return {key: header.isChecked()
                for key, (header, _body) in self._folds.items()}

    def foldOpen(self, key: str) -> bool:
        return key in self._folds and self._folds[key][0].isChecked()

    def setFoldOpen(self, key: str, opened: bool = True) -> bool:
        """Open or close the fold *key*, as its title does; False for an
        unknown key."""
        if key not in self._folds:
            return False
        self._folds[key][0].setChecked(bool(opened))
        return True

    def _button(self, text, name, handler, tip='') -> QPushButton:
        button = QPushButton(text, self)
        button.setObjectName(name)
        if tip:
            button.setToolTip(tip)
        button.clicked.connect(lambda _c=False: handler())
        return button

    def _linksGroup(self) -> QGroupBox:
        box, inner = self._group(self.tr('Model'), 'gmshToolsModel')
        for key, text, tip in (
                ('entities', self.tr('Entities…'),
                 self.tr('Open the Entities section: pick and name points, '
                         'curves, surfaces and volumes')),
                ('visibility', self.tr('Visibility and display…'),
                 self.tr('Hide and show entities, the display options and '
                         'the manipulator')),
                ('plugin_views', self.tr('Plugins…'),
                 self.tr('Run Gmsh plugins and keep their views'))):
            button = self._button(
                text, 'gmshTools_' + key, lambda k=key: self._link(k), tip)
            inner.addWidget(button)
        return box

    def _link(self, key: str) -> bool:
        action = self._links.get(key)
        if action is None:
            self._dock._say(self.tr('Open a project meshed with Gmsh first.'))
            return False
        opened = bool(action() is not False)
        self.showSection(key)
        return opened

    def _boxesGroup(self) -> QGroupBox:
        box, inner = self._group(self.tr('Bounding boxes'), 'gmshToolsBoxes')
        self._boxes = QCheckBox(self.tr('Show bounding boxes'), self)
        self._boxes.setToolTip(self.tr('Show or hide the bounding boxes (Alt+B)'))
        self._boxes.setObjectName('gmshToolsBoxesShow')
        self._boxes.toggled.connect(self._boxesToggled)
        inner.addWidget(self._boxes)
        inner.addWidget(self._button(
            self.tr('Fit to visible entities (Alt+Shift+1)'),
            'gmshToolsBoxesFit', self._dock.reset_to_visible,
            self.tr('Reset the view to the box around what is visible')))
        return box

    def _boxesToggled(self, on: bool) -> None:
        if not self._building:
            self._dock.set_bounding_boxes(on)

    def _placementGroup(self) -> QGroupBox:
        box, inner = self._group(self.tr('Place points'), 'gmshToolsPlacement')
        self._place = QCheckBox(self.tr('Click in the viewport to place points'),
                                self)
        self._place.setObjectName('gmshToolsPlaceActive')
        self._place.toggled.connect(self._placeToggled)
        inner.addWidget(self._place)
        row = QHBoxLayout()
        self._freeze = {}
        for axis in placing.AXES:
            check = QCheckBox(self.tr('Freeze %s') % axis, self)
            check.setObjectName('gmshToolsFreeze_' + axis)
            check.toggled.connect(
                lambda on, a=axis: self._freezeToggled(a, on))
            row.addWidget(check)
            self._freeze[axis] = check
        inner.addLayout(row)
        plane = QHBoxLayout()
        self._plane = QComboBox(self)
        self._plane.setObjectName('gmshToolsPlane')
        for name in placing.PLANES:
            self._plane.addItem(self.tr('%s plane') % name, name)
        self._plane.currentIndexChanged.connect(self._planeChanged)
        # DP-7926. The three lengths of placing, in the project's unit.
        self._offset = ModelLengthBox(self, minimum=-1e9, maximum=1e9)
        self._offset.setObjectName('gmshToolsPlaneOffset')
        self._offset.setToolTip(self.tr('Where the work plane cuts its axis'))
        self._offset.modelValueChanged.connect(self._planeChanged)
        plane.addWidget(self._plane, 1)
        # DP-6604. The number beside the plane is its offset: say so.
        offsetLabel = QLabel(self.tr('Offset'), self)
        offsetLabel.setBuddy(self._offset)
        plane.addWidget(offsetLabel)
        plane.addWidget(length_cell(self._offset), 1)
        inner.addLayout(plane)
        grid = QHBoxLayout()
        grid.addWidget(QLabel(self.tr('Snap'), self))
        self._grid = ModelLengthBox(self, maximum=1e9)
        self._grid.setObjectName('gmshToolsSnap')
        self._grid.setToolTip(self.tr('Round each coordinate to a multiple '
                                      'of this step; 0 is off'))
        self._grid.modelValueChanged.connect(self._gridChanged)
        grid.addWidget(length_cell(self._grid))
        grid.addWidget(QLabel(self.tr('Size'), self))
        self._size = ModelLengthBox(self, maximum=1e9)
        self._size.setObjectName('gmshToolsPointSize')
        self._size.setToolTip(self.tr('Mesh size at each new point; 0 is none'))
        self._size.modelValueChanged.connect(self._sizeChanged)
        grid.addWidget(length_cell(self._size))
        inner.addLayout(grid)
        placed = QHBoxLayout()                                # DP-9321
        self._pointCount = QLabel('', self)
        self._pointCount.setObjectName('gmshToolsPointCount')
        placed.addWidget(self._pointCount, 1)
        self._undoPoint = self._button(
            self.tr('Undo last point'), 'gmshToolsUndoPoint',
            self._undoLastPoint,
            self.tr('Remove the point built last. After another step, use '
                    'Remove last command under Build solid.'))
        placed.addWidget(self._undoPoint)
        inner.addLayout(placed)
        return box

    def _undoLastPoint(self) -> None:
        try:
            self._dock.undo_last_point()
        except Exception as error:                            # noqa: BLE001
            self._dock._say(str(error))                       # noqa: SLF001
        self.refresh()

    def _placeToggled(self, on: bool) -> None:
        if self._building:
            return
        if on:
            if not self._dock.start_placement():
                self._building = True
                self._place.setChecked(False)
                self._building = False
        else:
            self._dock.stop_placement()

    def _freezeToggled(self, axis: str, on: bool) -> None:
        if not self._building:
            self._dock.placement.placement.freeze(axis, on)

    def _planeChanged(self, *_args) -> None:
        if self._building:
            return
        self._dock.placement.placement.set_plane(
            self._plane.currentData(), self._offset.modelValue())

    def _gridChanged(self, value: float) -> None:
        if not self._building:
            self._dock.placement.placement.set_grid(value)

    def _sizeChanged(self, value: float) -> None:
        if not self._building:
            self._dock.placement.placement.set_size(value)

    def _previewGroup(self) -> QGroupBox:
        box, inner = self._group(self.tr('Previews'), 'gmshToolsPreviews')
        self._previewNote = QLabel('', self)
        self._previewNote.setObjectName('gmshToolsPreviewNote')
        self._previewNote.setWordWrap(True)
        inner.addWidget(self._previewNote)
        inner.addWidget(self._button(
            self.tr('Clear previews'), 'gmshToolsClearPreviews',
            self._dock.clear_previews,
            self.tr('Remove the sweep, transfinite and reclassify drawings')))
        return box

    def _partitionGroup(self) -> QGroupBox:
        box, inner = self._group(self.tr('Partitions'), 'gmshToolsPartitions')
        self._partition = QCheckBox(self.tr('Colour the mesh by partition'),
                                    self)
        self._partition.setObjectName('gmshToolsPartitionColour')
        self._partition.toggled.connect(self._partitionToggled)
        inner.addWidget(self._partition)
        self._ghost = QCheckBox(self.tr('Create ghost cells when partitioning'),
                                self)
        self._ghost.setObjectName('gmshToolsGhostCells')
        self._ghost.setToolTip(self.tr(
            'Mesh.PartitionCreateGhostCells: a ghost entity per partition '
            'with the elements that touch a neighbour'))
        self._ghost.toggled.connect(self._ghostToggled)
        inner.addWidget(self._ghost)
        return box

    def _partitionToggled(self, on: bool) -> None:
        if self._building:
            return
        if not self._dock.set_partition_colour(on):
            self._building = True
            self._partition.setChecked(self._dock.partition_colour())
            self._building = False

    def _ghostToggled(self, on: bool) -> None:
        if self._building:
            return
        if not self._dock.set_ghost_cells(on):
            self._building = True
            self._ghost.setChecked(self._dock.ghost_cells())
            self._building = False

    # -- state -------------------------------------------------------------- #

    def forgetCase(self) -> None:
        """DP-8168. The work plane, the frozen axes, the snap and the size
        were for the model that closed."""
        self._dock.placement.placement = placing.Placement()
        self.refresh()

    def showEvent(self, event) -> None:
        # DP-8168. Ghost cells are the project's: the tick said the last one's.
        super().showEvent(event)
        self.refresh()

    def refresh(self) -> None:
        """Show the dock's state in the controls."""
        dock = self._dock
        self._building = True
        try:
            self._boxes.setChecked(dock.bounding.shown())
            self._place.setChecked(dock.placement.active())
            placement = dock.placement.placement
            for axis, check in self._freeze.items():
                check.setChecked(axis in placement.frozen)
            index = self._plane.findData(placement.plane)
            if index >= 0:
                self._plane.setCurrentIndex(index)
            self._offset.setModelValue(placement.offset)
            self._grid.setModelValue(placement.grid)
            self._size.setModelValue(placement.size)
            self._pointCount.setText(                         # DP-9321
                self.tr('Points: {0}').format(dock.point_count()))
            self._undoPoint.setEnabled(dock.can_undo_point())
            self._partition.setChecked(dock.partition_colour())
            self._ghost.setChecked(dock.ghost_cells())
            self._previewNote.setText(self.tr(
                'Sweep: %d segments. Transfinite: %d entities. '
                'Reclassify: %d edges.') % (
                    dock.sweep.count, len(dock.qualify.painted),
                    dock.reclassify.count))
            self._status.setText(dock.status or dock.placement.status())
        finally:
            self._building = False
