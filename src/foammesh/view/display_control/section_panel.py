#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""The section controls: what the plane is, where it is, which way it moves.

What existed before this was one scalar per axis -- ``'{:.6g}'.format(
origin[normal])`` -- and an *Invert* checkbox. That is the whole positional
interface a section plane had: no normal, no way to say which direction the
plane should travel, and no reading of where the plane sits relative to the
model.

The panel is built in code rather than in Designer because it has two homes:
the Display Control dock, and the overlay pinned to the viewport itself. A
``.ui`` widget has one parent; this one is instantiated twice and both
instances drive the same section state.

Plan 37 UF7 (DP-1045). Each plane is now the canonical state of
`foammesh.core.section.plane_state` -- unit normal, persisted reference
point, signed offset in metres, keep side -- and every control writes that
one state: the Offset field (typed, in the model's unit), the −/+ step
buttons and PgUp/PgDn, the slider, the gizmo. *Flip* keeps the plane where it
is and keeps the other half. One selector holds the four section modes
(DP-1046), and a plane's handle is shown as soon as the plane is raised.
"""
from __future__ import annotations

import math
from enum import Enum, auto

from PySide6.QtCore import QEvent, QSize, Qt, Signal
from PySide6.QtWidgets import (
    QButtonGroup, QCheckBox, QComboBox, QFrame, QGridLayout, QHBoxLayout,
    QLabel, QLineEdit, QPushButton, QScrollArea, QSizePolicy, QSlider,
    QTabWidget,
    QVBoxLayout, QWidget)

from foammesh.view.case_change import AsBuilt
from foammesh.view.combo_items import item_enabled, set_item_enabled
from foammesh.core.section.plane_equation import from_equation, to_equation
from foammesh.core.section.modes import MODE_LABELS, MODE_TOOLTIPS, SectionMode
from foammesh.core import display_unit as project_unit
from foammesh.core.section import section_colour, stage_compare
from foammesh.core.section.pieces import (
    COMBINE_LABELS, COMBINE_TOOLTIPS, RULE_LABELS, RULE_TOOLTIPS,
    SCALE_LABELS, CellRule, Combine, Prefer, ScalePolicy)
from foammesh.core.section.plane_state import (
    FINE_FRACTION, PlaneState, display_unit, domain_step, from_display,
    clean, display_noise, rotated_normal, to_display, unit)
from foammesh.rendering.plane_widget import AXIS_NORMAL
from foammesh.core.quantities import aligned
from foammesh.view.theming.metrics import GAP, GAP_TIGHT, UnitLabel
from foammesh.view.widgets.enable_in_place import enable_in_place
from widgets.typed_number import NumberEdit


#: How many planes a section starts with. Three is the number that makes a
#: corner cut possible, which is what people actually build when they are
#: chasing a boundary layer into a fillet.
DEFAULT_PLANES = 3

#: Plan 37 UF11. The most planes one section holds (added, named, deleted on
#: the panel); a seventh is refused with the reason.
MAX_PLANES = 6

#: The position slider is integer-valued; this is its resolution across the
#: model's extent along the plane normal.
SLIDER_STEPS = 1000

#: Where the −/+ step comes from.
STEP_CELL = 'cell'
STEP_TYPED = 'typed'


def _middle(bounds) -> tuple:
    """The middle of the model a plane starts at, without noise (DP-8478)."""
    return project_unit.proposed_centre(bounds.toTuple())


class CutType(Enum):
    CLIP  = auto()  # noqa: E221
    SLICE = auto()


def _modeFor(cutType, crinkle) -> SectionMode:
    if cutType is CutType.SLICE:
        return SectionMode.SLICE
    return SectionMode.CLIP_WHOLE_CELLS if crinkle else SectionMode.CLIP


class SectionPlaneState:
    """One section plane: the canonical `PlaneState` plus a pivot on it.

    The pivot is the point the handle sits on and a turn of the normal holds
    still; it moves with the offset and stays through a flip. ``origin`` (the
    pivot) and ``normal`` (the normal VTK clips with, into the kept half) are
    the reading the viewport and the capture use; writing either keeps the
    reference and recomputes the offset.
    """

    def __init__(self, enabled=False, origin=None, normal=None,
                 reference=None, keep=1, name=''):
        self.enabled = bool(enabled)
        #: UF11. The user's name for the plane ('' = "Plane N").
        self.name = str(name or '')
        #: VI10 (F3a, F3b). Whether the plane's handle and its translucent
        #: sheet are drawn. A preference of the plane: raising, re-ticking,
        #: loading or seeding it reads these, it never forces them on.
        #: Deliberately not in `to_dict`, which is the cut's request: hiding
        #: a handle must not look like a different cut.
        self.handle_visible = True
        self.surface_visible = True
        self._placed = origin is not None
        pivot = tuple(float(value) for value in (origin or (0.0, 0.0, 0.0)))
        try:
            vtkNormal = unit(normal if normal is not None else (1.0, 0.0, 0.0))
        except ValueError:
            vtkNormal = (1.0, 0.0, 0.0)
        n = tuple(keep * value for value in vtkNormal)
        self._state = PlaneState.through(pivot, n, reference, keep)
        self._pivot = pivot

    # -- the canonical state ----------------------------------------------- #

    @property
    def state(self) -> PlaneState:
        return self._state

    @property
    def reference(self):
        return list(self._state.reference)

    @property
    def distance(self) -> float:
        return self._state.distance

    @property
    def keep(self) -> int:
        return self._state.keep

    def isPlaced(self) -> bool:
        return self._placed

    def setState(self, state: PlaneState, pivot=None):
        """Take *state*; the pivot is *pivot* (or the old one) put on it."""
        self._state = state
        self._pivot = state.project(self._pivot if pivot is None else pivot)
        self._placed = True

    def setDistance(self, metres):
        """Move to offset *metres* from the reference, along n."""
        delta = float(metres) - self._state.distance
        state = self._state.with_distance(metres)
        self._pivot = tuple(p + delta * n
                            for p, n in zip(self._pivot, state.normal))
        self._state = state

    def move(self, delta):
        self.setDistance(self._state.distance + float(delta))

    def flip(self):
        """The other half kept; the plane and its pivot stay."""
        self._state = self._state.flipped()

    def setUnitNormal(self, n):
        """Turn the canonical n (not the VTK normal) about the pivot."""
        self._state = self._state.with_normal(n, self._pivot)

    def placeAt(self, centre):
        """A fresh plane through *centre*, measured from it (offset 0)."""
        centre = tuple(float(value) for value in centre)
        self._state = PlaneState(self._state.normal, centre, 0.0,
                                 self._state.keep)
        self._pivot = centre
        self._placed = True

    def assign(self, other: 'SectionPlaneState'):
        self.enabled = other.enabled
        self.name = getattr(other, 'name', '')
        self.handle_visible = bool(getattr(other, 'handle_visible', True))
        self.surface_visible = bool(getattr(other, 'surface_visible', True))
        self._state = other._state
        self._pivot = tuple(other._pivot)
        self._placed = other._placed

    def copy(self) -> 'SectionPlaneState':
        clone = SectionPlaneState()
        clone.assign(self)
        return clone

    def to_dict(self):
        """What a saved view would persist (the reference included)."""
        result = {'enabled': self.enabled, 'pivot': list(self._pivot),
                  **self._state.to_dict()}
        if self.name:
            result['name'] = self.name
        return result

    @classmethod
    def from_dict(cls, data):
        plane = cls()
        plane.enabled = bool(data.get('enabled', False))
        plane.name = str(data.get('name') or '')
        plane.setState(PlaneState.from_dict(data),
                       data.get('pivot') or None)
        return plane

    # -- the viewport's reading ------------------------------------------- #

    @property
    def origin(self):
        return list(self._pivot)

    @origin.setter
    def origin(self, point):
        pivot = tuple(float(value) for value in point)
        self._state = PlaneState.through(pivot, self._state.normal,
                                         self._state.reference,
                                         self._state.keep)
        self._pivot = pivot
        self._placed = True

    @property
    def normal(self):
        return list(self._state.vtk_normal())

    @normal.setter
    def normal(self, values):
        n = unit(values)
        self.setUnitNormal(tuple(self._state.keep * value for value in n))

    def normalised(self):
        return list(self._state.vtk_normal())

    def __repr__(self):
        return ('SectionPlaneState(enabled={0}, origin={1}, normal={2}, '
                'reference={3}, distance={4:.9g}, keep={5})').format(
                    self.enabled, self.origin, self.normal, self.reference,
                    self.distance, self.keep)


#: VI10 (F3b). The sheet's opacity slider, in percent: none to half, with
#: the long-standing 16 % as the start.
MAX_SHEET_PERCENT = 50
DEFAULT_SHEET_PERCENT = 16

#: What a tilt or turn box starts at: no turn. A value, not a label -- the
#: box's name ('Tilt angle', 'Turn angle') says what the number is.
_NO_TURN = format(0, 'd')


def _field(width=72):
    edit = NumberEdit()
    edit.setMaximumWidth(width)
    edit.setAlignment(Qt.AlignmentFlag.AlignRight)
    return edit


#: Plan 45 L (P4). The width of a row's caption ("Offset", "Drag").
CAPTION_WIDTH = 58

#: Plan 45 L (P4). A combo box asks for this many characters at least and
#: grows with the row; its list still shows every item whole.
COMBO_CHARS = 12

#: Plan 45 L. A plane's origin-and-normal line starts under its name.
CHECK_INDENT = 22

#: Plan 45 V7. An axis preset reads on one line, the plane it sets and its
#: normal: "YZ (X)". Two lines ("YZ" over "X") did not fit the one control
#: height (24 px compact) and were cut at 1280 x 800.
PRESET_TEXT = '{0} ({1})'

#: Plan 45 V7. A unit-vector component this close to zero reads 0.
NORMAL_NOISE = 1.0e-9


def _fitCombo(box):
    """Plan 45 L. A combo box sized by the row, not by its longest item."""
    box.setSizeAdjustPolicy(
        QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
    box.setMinimumContentsLength(COMBO_CHARS)
    box.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
    return box


def _compactButton(text, tooltip):
    """A small button, as wide as its text and the theme's padding ask.

    Plan 45 V7. It used to be capped at 34 px (46 for an axis preset), under
    the 39 px the theme's padding asks for a one-glyph button, so the glyph
    sat in a squeezed button and a preset's text was cut."""
    button = QPushButton(text)
    button.setToolTip(tooltip)
    button.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
    return button


class _WholeScroll(QScrollArea):
    """A scroll area that asks for the whole of what it holds, and scrolls
    only when it is given less."""

    def __init__(self, widget):
        super().__init__()
        self.setObjectName('sectionTabsScroll')
        self.setWidgetResizable(True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setWidget(widget)

    def sizeHint(self):
        return self.widget().sizeHint()

    def minimumSizeHint(self):
        return QSize(self.widget().minimumSizeHint().width(), 80)

    def eventFilter(self, watched, event):
        # The tabs grew or shrank: the panel is as tall as they now ask.
        if event.type() == QEvent.Type.LayoutRequest:
            self.updateGeometry()
        return super().eventFilter(watched, event)


class SectionPanel(QWidget):
    """Editing surface for a list of :class:`SectionPlaneState`."""

    #: The section changed and should be re-applied to the scene.
    sectionChanged = Signal()
    #: The panel came on screen: what it offers is asked again.
    shown = Signal()
    #: DP-8739. The Position slider is being pulled, and was let go.
    positionPulled = Signal()
    positionReleased = Signal()
    #: The set of planes that want a visible gizmo changed.
    gizmosChanged = Signal()
    #: DP-7078. *Clear* was pressed (or the local API's section off, which
    #: presses it): every plane is down, and the panel's host folds it away.
    cleared = Signal()
    #: The user asked for the plane normal to follow the current camera.
    viewNormalRequested = Signal()
    #: A plane row was selected; the argument is its index.
    activePlaneChanged = Signal(int)
    #: Plan 37 UF6. "Load full volume" was pressed on a boundary-only section.
    loadVolumeRequested = Signal()
    #: Plan 37 UF10. "Load cells for the cut" was pressed: compute the exact
    #: section of the cells the planes meet in the mesh worker.
    loadCellsRequested = Signal()
    #: Plan 39 VI11. Stop the section being worked out (the worker's cut
    #: or a filter over the volume); what is on screen stays.
    cancelSectionRequested = Signal()
    #: Plan 37 UF7. *Look along plane* was turned on (True) or off.
    lookAlongRequested = Signal(bool)
    #: Plan 37 UF9. *Colour cut by* changed; the argument is the choice's key
    #: (`core.section.section_colour`).
    colourChanged = Signal(str)
    #: Plan 37 UF11. A plane was added, renamed or deleted.
    planesChanged = Signal()
    #: Plan 37 UF11. Save the section on screen under this name.
    saveSectionRequested = Signal(str)
    #: Plan 37 UF11. Put the saved section with this ID back on screen.
    loadSectionRequested = Signal(str)
    #: Plan 37 UF11. Delete the saved section with this ID.
    deleteSectionRequested = Signal(str)
    #: Plan 37 UF11. Cut the kept snapshots of these stages with the same
    #: planes and show them side by side.
    compareRequested = Signal(list)
    #: Plan 37 UF11. Take the stage comparison down.
    compareCleared = Signal()
    #: Plan 37 UF11. Freeze the cells the worker's section shows.
    freezeRequested = Signal()
    #: Plan 37 UF11. Let the frozen cells go.
    unfreezeRequested = Signal()
    #: Plan 39 VI10b (F2f). *Keep larger* / *Keep smaller* was pressed; the
    #: argument is ``'larger'`` or ``'smaller'``.
    keepPieceRequested = Signal(str)
    #: Plan 39 VI10b (F2h). The colour scale policy changed (its key).
    colourScaleChanged = Signal(str)
    #: Plan 39 VI10b (F2h). *Rescale to cut* was pressed.
    rescaleRequested = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)

        self._planes = [SectionPlaneState() for _ in range(DEFAULT_PLANES)]
        self._active = 0
        #: VI10b. The plane shown on its own (the others masked off without
        #: being turned off), or None. A view choice, never saved.
        self._solo = None
        self._bounds = None
        self._updating = False
        #: UF7. Where the cell-scale step comes from (the section tool), the
        #: step a run of nudges holds fixed, and the last one that was found.
        self._stepProvider = None
        self._gestureStep = None
        self._lastStep = None
        #: While a handle is dragged the step note holds still: finding the
        #: cell-scale step reads every cell on screen (MEASURED 2026-10-01,
        #: 4.9 M hexes: 545 ms a move, 98 % of the drag frame).
        self._stepHeld = False

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(GAP)
        #: Plan 45 L (P4). Every row of the panel, in build order: a strip of
        #: three controls or fewer, so it reads whole in the popover under
        #: the top bar's Section button at 1280 px.
        self._rows = []

        #: Plan 40 UXE2. The groups that are about the section as a whole
        #: (mode, saved sections, status and cancel, colour, compare, freeze),
        #: as against the planes. `sectionHalf` hands them to a second host.
        self._sectionSide = [
            self._buildModeRow(), self._buildSaved(), self._buildStatus(),
            self._buildColour(), self._buildCompare(), self._buildFreeze()]
        self._sectionHost = None

        # Plan 45 L (P5). One panel, two tabs: the planes (*Cut plane*) and
        # the section as a whole (*Section*).
        self._tabs = QTabWidget()
        self._tabs.setObjectName('sectionTabs')
        self._tabs.setDocumentMode(True)
        self._tabs.tabBar().setDrawBase(False)              # DP-9636
        self._tabs.setUsesScrollButtons(False)
        cutTab = QWidget()
        cutTab.setObjectName('sectionCutTab')
        cutColumn = QVBoxLayout(cutTab)
        cutColumn.setContentsMargins(0, GAP_TIGHT, 0, 0)
        cutColumn.setSpacing(GAP)
        cutColumn.addWidget(self._buildPlaneRows())
        cutColumn.addWidget(self._separator())
        cutColumn.addWidget(self._buildPlacement())
        cutColumn.addWidget(self._buildMore())
        cutColumn.addStretch(1)
        sectionTab = QWidget()
        sectionTab.setObjectName('sectionSectionTab')
        sectionColumn = QVBoxLayout(sectionTab)
        sectionColumn.setContentsMargins(0, GAP_TIGHT, 0, 0)
        sectionColumn.setSpacing(GAP)
        for widget in self._sectionSide:
            sectionColumn.addWidget(widget)
        sectionColumn.addStretch(1)
        self._cutTab = cutTab
        self._sectionTab = sectionTab
        self._tabs.addTab(cutTab, self.tr('Cut plane'))
        self._tabs.addTab(sectionTab, self.tr('Section'))
        # DP-9040. The tabs are what scrolls: Live, Clear and Apply stay in
        # sight under them in a low window.
        self._tabsScroll = _WholeScroll(self._tabs)
        layout.addWidget(self._tabsScroll, 1)
        layout.addWidget(self._buildFooter())

        self._connectSignalsSlots()
        self._syncFromState()
        project_unit.subscribe(self._syncFromState)             # DP-7891
        self._asBuilt = AsBuilt(self, but=(self._advancedButton,))

    #: Plan 45 L. The tab keys `showTab` takes.
    TAB_CUT = 'cut'
    TAB_SECTION = 'section'

    def tabs(self) -> QTabWidget:
        return self._tabs

    def showTab(self, key: str) -> None:
        """Bring the *Cut plane* (``'cut'``) or *Section* tab forward."""
        page = self._sectionTab if key == self.TAB_SECTION else self._cutTab
        index = self._tabs.indexOf(page)
        if index >= 0:
            self._tabs.setCurrentIndex(index)

    def currentTab(self) -> str:
        if self._tabs.currentWidget() is self._sectionTab:
            return self.TAB_SECTION
        return self.TAB_CUT

    def rows(self) -> list:
        """Plan 45 L (P4). The panel's rows (each three controls or fewer)."""
        return list(self._rows)

    def _row(self, caption, *widgets, stretch=True, name=''):
        """A row of the panel: an optional caption, then *widgets* (three
        at most), left to right."""
        assert len(widgets) <= 3, 'a section row holds three controls or fewer'
        row = QWidget()
        row.setProperty('sectionRow', True)
        if name:
            row.setObjectName(name)
        strip = QHBoxLayout(row)
        strip.setContentsMargins(0, 0, 0, 0)
        strip.setSpacing(GAP_TIGHT)
        if caption is not None:
            label = caption if isinstance(caption, QLabel) else QLabel(caption)
            label.setMinimumWidth(CAPTION_WIDTH)
            strip.addWidget(label)
            if widgets and isinstance(widgets[0], QWidget):
                label.setBuddy(widgets[0])
        for widget in widgets:
            if isinstance(widget, QWidget):
                strip.addWidget(widget)
            else:
                strip.addLayout(widget)
        if stretch:
            strip.addStretch(1)
        self._rows.append(row)
        return row

    def sectionHalf(self) -> QWidget:
        """Plan 40 UXE2. The section-wide groups on a host of their own.

        The viewport rail shows the planes (*Cut plane*) and the section as a
        whole (*Section*) in two popovers; both are this one panel, so every
        signal and every piece of state stays where it was. Calling it again
        returns the same host. Plan 45 L: the groups leave the panel's own
        *Section* tab, which goes with them.
        """
        if self._sectionHost is None:
            host = QWidget()
            host.setObjectName('sectionHalf')
            column = QVBoxLayout(host)
            column.setContentsMargins(0, 0, 0, 0)
            column.setSpacing(GAP)
            for widget in self._sectionSide:
                column.addWidget(widget)
            column.addStretch(1)
            self._sectionHost = host
            index = self._tabs.indexOf(self._sectionTab)
            if index >= 0:
                self._tabs.removeTab(index)
            self._tabs.tabBar().setVisible(False)
        return self._sectionHost

    # -- construction ------------------------------------------------------ #

    def _separator(self):
        line = QFrame()
        line.setFrameShape(QFrame.Shape.HLine)
        line.setFrameShadow(QFrame.Shadow.Sunken)
        return line

    def _buildModeRow(self):
        self._modeBox = QComboBox()
        self._modeBox.setObjectName('sectionMode')
        self._modeBox.setAccessibleName(self.tr('Section mode'))
        for mode, label in MODE_LABELS.items():
            self._modeBox.addItem(self.tr(label), mode)
            self._modeBox.setItemData(
                self._modeBox.count() - 1, self.tr(MODE_TOOLTIPS[mode]),
                Qt.ItemDataRole.ToolTipRole)
        self._modeBox.setCurrentIndex(self._modeBox.findData(SectionMode.CLIP))
        _fitCombo(self._modeBox)
        return self._row(self.tr('Show'), self._modeBox, stretch=False,
                         name='sectionModeRow')

    def _buildPieces(self):
        """Plan 39 VI10b (F2f, F2g). How several planes combine and which
        whole cells survive."""
        widget = QWidget()
        column = QVBoxLayout(widget)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(GAP_TIGHT)

        self._combineBox = QComboBox()
        self._combineBox.setObjectName('sectionCombine')
        self._combineBox.setAccessibleName(self.tr('Planes combine'))
        for member, text in COMBINE_LABELS.items():
            self._combineBox.addItem(self.tr(text), member)
            self._combineBox.setItemData(
                self._combineBox.count() - 1,
                self.tr(COMBINE_TOOLTIPS[member]),
                Qt.ItemDataRole.ToolTipRole)
        _fitCombo(self._combineBox)
        column.addWidget(self._row(self.tr('Combine'), self._combineBox,
                                   stretch=False))

        self._largerButton = QPushButton(self.tr('Keep larger'))
        self._largerButton.setObjectName('sectionKeepLarger')
        self._smallerButton = QPushButton(self.tr('Keep smaller'))
        self._smallerButton.setObjectName('sectionKeepSmaller')
        column.addWidget(self._row(
            QLabel(''), self._largerButton, self._smallerButton))

        self._ruleBox = QComboBox()
        self._ruleBox.setObjectName('sectionCellRule')
        self._ruleBox.setAccessibleName(self.tr('Whole-cell rule'))
        for member, text in RULE_LABELS.items():
            self._ruleBox.addItem(self.tr(text), member)
            self._ruleBox.setItemData(
                self._ruleBox.count() - 1, self.tr(RULE_TOOLTIPS[member]),
                Qt.ItemDataRole.ToolTipRole)
        _fitCombo(self._ruleBox)
        column.addWidget(self._row(self.tr('Whole cells'), self._ruleBox,
                                   stretch=False))

        # Plan 42 SG12. Gmsh meshes can hold line and point elements; the
        # box is there only while one is on screen.
        self._curvesBox = QCheckBox(self.tr('Also clip curves and points'))
        self._curvesBox.setObjectName('sectionClipCurves')
        self._curvesBox.setChecked(True)
        self._curvesBox.setToolTip(self.tr(
            'Clip the line and point elements of the mesh with the planes. '
            'Off: they stay whole.'))
        self._curvesBox.setVisible(False)
        column.addWidget(self._curvesBox)
        return widget

    def clipCurves(self) -> bool:
        return self._curvesBox.isChecked()

    def setCurvesOffered(self, offered: bool) -> None:
        self._curvesBox.setVisible(bool(offered))

    def curvesOffered(self) -> bool:
        return not self._curvesBox.isHidden()

    def _buildSaved(self):
        """Plan 37 UF11. Sections saved with the case, by name."""
        widget = QWidget()
        column = QVBoxLayout(widget)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(GAP_TIGHT)
        self._savedBox = QComboBox()
        self._savedBox.setObjectName('sectionSaved')
        self._savedBox.setAccessibleName(self.tr('Saved sections'))
        self._savedBox.setToolTip(self.tr(
            'Sections saved with this case. Choosing one puts its planes, '
            'mode and colour back.'))
        _fitCombo(self._savedBox)
        self._savedName = QLineEdit()
        self._savedName.setObjectName('sectionSavedName')
        self._savedName.setAccessibleName(self.tr('Section name'))
        self._savedName.setPlaceholderText(self.tr('Section name'))
        self._savedName.setMaxLength(60)
        self._saveButton = QPushButton(self.tr('Save'))
        self._saveButton.setObjectName('sectionSave')
        self._saveButton.setToolTip(self.tr(
            'Save these planes, the mode and the colour with the case under '
            'this name (a section of the same name is replaced)'))
        self._deleteSavedButton = QPushButton(self.tr('Delete'))
        self._deleteSavedButton.setObjectName('sectionDeleteSaved')
        self._deleteSavedButton.setToolTip(
            self.tr('Delete the chosen saved section'))
        self._savedNote = QLabel()
        self._savedNote.setObjectName('sectionSavedNote')
        self._savedNote.setWordWrap(True)
        self._savedNote.setVisible(False)
        column.addWidget(self._row(self.tr('Saved'), self._savedBox,
                                   stretch=False))
        column.addWidget(self._row(QLabel(''), self._savedName,
                                   self._saveButton, self._deleteSavedButton,
                                   stretch=False))
        column.addWidget(self._savedNote)
        self._savedReadOnly = ''
        self.setSavedSections([])
        return widget

    def setSavedSections(self, sections, readOnly='', note='',
                         current=None):
        """*sections*: ``[(id, name)]``. *readOnly*: why saving is refused
        (``''``: it is not). *current*: the ID to show as chosen."""
        self._savedReadOnly = readOnly
        self._savedBox.blockSignals(True)
        try:
            self._savedBox.clear()
            self._savedBox.addItem(self.tr('Unsaved section'), None)
            for sectionId, name in sections:
                self._savedBox.addItem(name, sectionId)
            index = self._savedBox.findData(current) if current else 0
            self._savedBox.setCurrentIndex(max(index, 0))
        finally:
            self._savedBox.blockSignals(False)
        self._savedBox.setEnabled(bool(sections))
        text = readOnly or note
        self._savedNote.setText(text)
        self._savedNote.setVisible(bool(text))
        self._saveButton.setEnabled(not readOnly)
        self._saveButton.setToolTip(readOnly or self.tr(
            'Save these planes, the mode and the colour with the case under '
            'this name (a section of the same name is replaced)'))
        self._syncSavedActions()

    def savedSections(self):
        return [(self._savedBox.itemData(i), self._savedBox.itemText(i))
                for i in range(1, self._savedBox.count())]

    def savedNote(self) -> str:
        return self._savedNote.text()

    def currentSavedId(self):
        return self._savedBox.currentData()

    def _syncSavedActions(self):
        chosen = self._savedBox.currentData() is not None
        self._deleteSavedButton.setEnabled(chosen and not self._savedReadOnly)
        if chosen:
            self._savedName.setText(self._savedBox.currentText())

    def _savedPicked(self, _index):
        self._syncSavedActions()
        sectionId = self._savedBox.currentData()
        if sectionId is not None:
            self.loadSectionRequested.emit(str(sectionId))

    def _saveClicked(self):
        name = self._savedName.text().strip()
        if not name:
            self._savedNote.setText(self.tr('A saved section needs a name.'))
            self._savedNote.setVisible(True)
            return
        self.saveSectionRequested.emit(name)

    def _deleteSavedClicked(self):
        sectionId = self._savedBox.currentData()
        if sectionId is not None:
            self.deleteSectionRequested.emit(str(sectionId))

    def _buildPlaneRows(self):
        """The planes list. Plan 45 L (P4): a plane is one row -- its tick,
        its name and its three switches (handle, sheet, solo) as one cluster
        -- with the origin and normal read beneath it."""
        widget = QWidget()
        widget.setObjectName('sectionPlaneList')
        column = QVBoxLayout(widget)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(GAP_TIGHT)

        self._enableBoxes = []
        self._gizmoButtons = []
        self._sheetButtons = []
        self._selectButtons = []
        self._summaries = []
        self._rowWidgets = []
        #: Plan 45 L. Each plane's row and the line beneath it.
        self._planeRowHosts = []
        self._gizmoGroup = QButtonGroup(self)
        self._gizmoGroup.setExclusive(False)
        self._sheetGroup = QButtonGroup(self)
        self._sheetGroup.setExclusive(False)
        self._soloGroup = QButtonGroup(self)
        self._soloGroup.setExclusive(False)
        self._soloButtons = []
        self._selectGroup = QButtonGroup(self)

        for index in range(MAX_PLANES):
            enable = QCheckBox()
            enable.setToolTip(self.tr('Use plane {0}').format(index + 1))
            enable.setAccessibleName(self.tr('Enable plane {0}').format(index + 1))

            select = QPushButton(self.tr('Plane {0}').format(index + 1))
            select.setCheckable(True)
            select.setChecked(index == 0)
            select.setToolTip(self.tr('Edit this plane below'))
            select.setSizePolicy(QSizePolicy.Policy.Expanding,
                                 QSizePolicy.Policy.Fixed)
            self._selectGroup.addButton(select, index)

            summary = QLabel()
            summary.setToolTip(self.tr('Origin and normal of this plane'))
            summary.setWordWrap(True)
            summary.setIndent(CHECK_INDENT)

            gizmo = _compactButton(
                self.tr('◈'), self.tr('Show the draggable handle for this plane'))
            gizmo.setCheckable(True)
            self._gizmoGroup.addButton(gizmo, index)
            # VI10 (F3b). The sheet alone, keeping the arrow and the outline.
            sheet = _compactButton(
                self.tr('▭'), self.tr('Show the sheet of this plane'))
            sheet.setCheckable(True)
            sheet.setChecked(True)
            sheet.setAccessibleName(
                self.tr('Show sheet of plane {0}').format(index + 1))
            self._sheetGroup.addButton(sheet, index)

            # VI10b (F2f). Show only this plane's cut, the others masked off
            # without being turned off.
            solo = _compactButton(
                self.tr('S'), self.tr("Show only this plane's cut"))
            solo.setCheckable(True)
            solo.setAccessibleName(
                self.tr('Show only the cut of plane {0}').format(index + 1))
            self._soloGroup.addButton(solo, index)

            switches = QHBoxLayout()
            switches.setContentsMargins(0, 0, 0, 0)
            switches.setSpacing(0)
            for button in (gizmo, sheet, solo):
                switches.addWidget(button)
            row = self._row(None, enable, select, switches, stretch=False)
            column.addWidget(row)
            column.addWidget(summary)

            self._enableBoxes.append(enable)
            self._selectButtons.append(select)
            self._summaries.append(summary)
            self._gizmoButtons.append(gizmo)
            self._sheetButtons.append(sheet)
            self._soloButtons.append(solo)
            self._rowWidgets.append(
                (enable, select, summary, gizmo, sheet, solo))
            self._planeRowHosts.append(row)

        column.addWidget(self._buildPlaneHint())
        column.addWidget(self._buildPlaneActions())
        return widget

    def _buildPlaneHint(self):
        """VI10 (F2b). Say how the sheet and the arrow are used, once."""
        self._planeHint = QLabel(self.tr(
            'Drag the sheet to slide the plane, the arrow to turn it. '
            'Press H to hide the handle.'))
        self._planeHint.setObjectName('sectionPlaneHint')
        self._planeHint.setWordWrap(True)
        self._planeHint.setAccessibleName(self.tr('Plane handle help'))
        self._planeHint.setVisible(False)
        #: The hint is for the first plane raised; the first drag of a handle
        #: or the plane being set by hand retires it.
        self._hintRetired = False
        return self._planeHint

    def _buildPlaneActions(self):
        """Plan 37 UF11. Name the plane being edited; add or delete one."""
        self._nameEdit = QLineEdit()
        self._nameEdit.setObjectName('sectionPlaneName')
        self._nameEdit.setAccessibleName(self.tr('Plane name'))
        self._nameEdit.setPlaceholderText(self.tr('Plane name'))
        self._nameEdit.setToolTip(self.tr(
            'The name of the plane being edited. Press Enter to rename it.'))
        self._nameEdit.setMaxLength(40)
        self._addPlaneButton = QPushButton(self.tr('Add plane'))
        self._addPlaneButton.setObjectName('sectionAddPlane')
        self._deletePlaneButton = QPushButton(self.tr('Delete plane'))
        self._deletePlaneButton.setObjectName('sectionDeletePlane')
        self._planeNote = QLabel()
        self._planeNote.setObjectName('sectionPlaneNote')
        self._planeNote.setWordWrap(True)
        self._planeNote.setAccessibleName(self.tr('Plane note'))
        self._planeNote.setVisible(False)
        outer = QWidget()
        column = QVBoxLayout(outer)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(GAP_TIGHT)
        column.addWidget(self._row(
            None, self._nameEdit, self._addPlaneButton,
            self._deletePlaneButton, stretch=False))
        column.addWidget(self._planeNote)
        return outer

    # -- UF11: adding, naming and deleting planes ------------------------- #

    def planeName(self, index) -> str:
        """The plane's own name, or "Plane N" for one never named."""
        plane = self._planes[index]
        return plane.name or self.tr('Plane {0}').format(index + 1)

    def planeNames(self) -> list[str]:
        return [self.planeName(index) for index in range(len(self._planes))]

    def planeNote(self) -> str:
        return self._planeNote.text()

    def _note(self, text):
        self._planeNote.setText(project_unit.in_text(text))
        self._planeNote.setVisible(bool(text))

    def _freeName(self):
        taken = set(self.planeNames())
        number = len(self._planes) + 1
        while self.tr('Plane {0}').format(number) in taken:
            number += 1
        return self.tr('Plane {0}').format(number)

    def addPlane(self, name=None):
        """A new, lowered plane, made the one being edited.

        ``(True, '')``, or ``(False, reason)`` with nothing changed.
        """
        if len(self._planes) >= MAX_PLANES:
            reason = self.tr(
                'A section holds at most {0} planes. Delete one to add '
                'another.').format(MAX_PLANES)
            self._note(reason)
            return False, reason
        text = self._freeName() if name is None else str(name).strip()
        refusal = self._nameRefusal(text, None)
        if refusal:
            self._note(refusal)
            return False, refusal
        plane = SectionPlaneState(name=text)
        if self._bounds is not None:
            plane.placeAt(_middle(self._bounds))
        self._planes.append(plane)
        self._note('')
        self._selectPlane(len(self._planes) - 1)
        self.planesChanged.emit()
        return True, ''

    def renamePlane(self, index, name):
        if not 0 <= index < len(self._planes):
            return False, self.tr('There is no plane {0}.').format(index + 1)
        text = str(name or '').strip()
        refusal = self._nameRefusal(text, index)
        if refusal:
            self._note(refusal)
            self._syncFromState()
            return False, refusal
        if text == self.planeName(index):
            return True, ''
        self._planes[index].name = text
        self._note('')
        self._syncFromState()
        self.planesChanged.emit()
        return True, ''

    def _nameRefusal(self, text, index):
        if not text:
            return self.tr('A plane needs a name.')
        for other, taken in enumerate(self.planeNames()):
            if other != index and taken == text:
                return self.tr('Another plane is already called '
                               '"{0}".').format(text)
        return ''

    def deletePlane(self, index=None):
        """Delete plane *index* (the one being edited when ``None``)."""
        index = self._active if index is None else int(index)
        if not 0 <= index < len(self._planes):
            return False, self.tr('There is no plane {0}.').format(index + 1)
        if len(self._planes) <= 1:
            reason = self.tr('A section keeps at least one plane.')
            self._note(reason)
            return False, reason
        wasCutting = self._planes[index].enabled
        self._solo = None
        # A plane keeps the name it was shown with: "Plane 3" does not
        # become "Plane 2" because the plane before it went.
        for position, plane in enumerate(self._planes):
            if not plane.name:
                plane.name = self.planeName(position)
        # The handle ticks belong to planes, not rows: they move up with them.
        wanted = [i - (i > index) for i in self.gizmoIndexes() if i != index]
        del self._planes[index]
        active = self._active
        if active > index or active >= len(self._planes):
            active -= 1
        self._active = max(active, 0)
        wasUpdating = self._updating
        self._updating = True
        try:
            for position, button in enumerate(self._gizmoButtons):
                button.setChecked(position in wanted)
            self._selectButtons[self._active].setChecked(True)
        finally:
            self._updating = wasUpdating
        self._gestureStep = None
        self._note('')
        self._syncFromState()
        self.planesChanged.emit()
        self.activePlaneChanged.emit(self._active)
        if wasCutting:
            self._emitChanged()
        self.gizmosChanged.emit()
        return True, ''

    def _nameEdited(self):
        if self._updating:
            return
        self.renamePlane(self._active, self._nameEdit.text())

    def _buildPlacement(self):
        """Plan 45 L (P4). The plane being edited, in rows of three controls
        or fewer: the normal, the offset and its step, the position, how a
        handle drags and where the plane snaps to."""
        widget = QWidget()
        column = QVBoxLayout(widget)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(GAP_TIGHT)

        presets = QHBoxLayout()
        presets.setContentsMargins(0, 0, 0, 0)
        presets.setSpacing(0)
        self._axisButtons = []
        # VI10 (F2c). A plane is named by the axes it spans; the letter
        # beneath is the normal the button sets.
        for axis, (label, spans) in enumerate(
                (('X', 'YZ'), ('Y', 'XZ'), ('Z', 'XY'))):
            button = _compactButton(
                PRESET_TEXT.format(spans, label),
                self.tr('{0} plane (normal {1})').format(spans, label))
            button.setAccessibleName(
                self.tr('{0} plane, normal {1}').format(spans, label))
            presets.addWidget(button)
            self._axisButtons.append(button)
        self._viewNormalButton = QPushButton(self.tr('View normal'))
        self._viewNormalButton.setObjectName('sectionViewNormal')
        self._viewNormalButton.setToolTip(
            self.tr('Cut along whatever you are currently looking down'))
        self._flipButton = QPushButton(self.tr('Flip'))
        self._flipButton.setObjectName('sectionFlip')
        self._flipButton.setToolTip(self.tr(
            'Keep the other side of the plane instead. The plane stays '
            'where it is.'))
        self._lookButton = QPushButton(self.tr('Look along plane'))
        self._lookButton.setObjectName('sectionLookAlong')
        self._lookButton.setCheckable(True)
        self._lookButton.setToolTip(self.tr(
            'Look straight at the cut, square on, without perspective. Press '
            'again to put the camera back.'))
        column.addWidget(self._row(
            self.tr('Normal'), presets, self._viewNormalButton,
            self._flipButton, name='sectionNormalRow'))

        self._offsetEdit = _field(96)
        self._offsetEdit.setObjectName('sectionOffset')
        self._offsetEdit.setAccessibleName(self.tr('Plane offset'))
        self._offsetUnit = QLabel()
        self._offsetUnit.setObjectName('sectionOffsetUnit')
        offsetField = QHBoxLayout()
        offsetField.setContentsMargins(0, 0, 0, 0)
        offsetField.setSpacing(GAP_TIGHT)
        offsetField.addWidget(self._offsetEdit)
        offsetField.addWidget(self._offsetUnit)
        self._stepDown = _compactButton(
            '−', self.tr('Move the plane back one step. Keyboard: PgDn, '
                              'or Shift+PgDn for a fine step.'))
        self._stepDown.setObjectName('sectionStepBack')
        self._stepDown.setAccessibleName(self.tr('Step plane back'))
        self._stepUp = _compactButton(
            '+', self.tr('Move the plane on one step. Keyboard: PgUp, '
                         'or Shift+PgUp for a fine step.'))
        self._stepUp.setObjectName('sectionStepForward')
        self._stepUp.setAccessibleName(self.tr('Step plane forward'))
        column.addWidget(self._row(
            self.tr('Offset'), offsetField, self._stepDown, self._stepUp,
            name='sectionOffsetRow'))

        self._stepChoice = QComboBox()
        self._stepChoice.setObjectName('sectionStepChoice')
        self._stepChoice.setAccessibleName(self.tr('Step size'))
        self._stepChoice.addItem(self.tr('Cell-scale step'), STEP_CELL)
        self._stepChoice.addItem(self.tr('Typed step'), STEP_TYPED)
        self._stepChoice.setToolTip(self.tr(
            'Cell-scale: about one cell across the plane (the median '
            'thickness of the cells it cuts) — approximate, it can skip a '
            'cell where the mesh is graded. Typed: the distance you enter.'))
        self._stepEdit = _field(72)
        self._stepEdit.setObjectName('sectionStep')
        self._stepEdit.setAccessibleName(self.tr('Typed step'))
        self._stepEdit.setPlaceholderText(self.tr('step'))
        self._stepNote = QLabel()
        self._stepNote.setObjectName('sectionStepNote')
        self._stepNote.setWordWrap(True)
        self._stepNote.setIndent(CAPTION_WIDTH)
        column.addWidget(self._row(
            self.tr('Step'), self._stepChoice, self._stepEdit,
            name='sectionStepRow'))
        column.addWidget(self._stepNote)

        self._positionSlider = QSlider(Qt.Orientation.Horizontal)
        self._positionSlider.setObjectName('sectionPosition')
        self._positionSlider.setRange(0, SLIDER_STEPS)
        self._positionSlider.setValue(SLIDER_STEPS // 2)
        self._positionSlider.setToolTip(
            self.tr('Sweep the plane across the model along its normal'))
        self._positionSlider.setAccessibleName(self.tr('Plane position'))
        column.addWidget(self._row(
            self.tr('Position'), self._positionSlider, stretch=False,
            name='sectionPositionRow'))

        self._dragAxis = QComboBox()
        self._dragAxis.setObjectName('sectionDragAxis')
        self._dragAxis.addItem(self.tr('Free'), None)
        self._dragAxis.addItem(self.tr('Along X'), 0)
        self._dragAxis.addItem(self.tr('Along Y'), 1)
        self._dragAxis.addItem(self.tr('Along Z'), 2)
        self._dragAxis.addItem(self.tr('Along normal'), AXIS_NORMAL)
        self._dragAxis.setCurrentIndex(4)
        self._dragAxis.setToolTip(
            self.tr('Which direction the handle is allowed to move in'))
        # DP-695. A placed plane that any handle press can move is a plane
        # that moves while the user only meant to turn the model.
        self._lock = QCheckBox(self.tr('Lock'))
        self._lock.setObjectName('sectionLock')
        self._lock.setToolTip(self.tr(
            'Keep the plane where it is: its handles stay visible but every '
            'drag in the viewport turns the camera. Ctrl+drag a handle to '
            'move the plane anyway; untick to drag handles without Ctrl.'))
        self._lock.setAccessibleName(self.tr('Lock section plane'))
        column.addWidget(self._row(
            self.tr('Drag'), self._dragAxis, self._lock,
            name='sectionDragRow'))

        self._snapCentre = QPushButton(self.tr('Centre'))
        self._snapCentre.setObjectName('sectionSnapCentre')
        self._snapCentre.setToolTip(self.tr('Put the plane through the middle of the model'))
        self._snapOrigin = QPushButton(self.tr('Origin'))
        self._snapOrigin.setObjectName('sectionSnapOrigin')
        self._snapOrigin.setToolTip(self.tr('Put the plane through (0, 0, 0)'))
        column.addWidget(self._row(
            self.tr('Place'), self._snapCentre, self._snapOrigin,
            self._lookButton, name='sectionPlaceRow'))
        return widget

    def _buildMore(self):
        """Plan 45 L (P4). *More…*: how the planes combine, which whole
        cells stay, and the typed entry (point, normal, turns, equation). The
        button keeps the Advanced button's name and signal."""
        self._advancedButton = QPushButton(self.tr('More…'))
        self._advancedButton.setObjectName('sectionAdvanced')
        self._advancedButton.setCheckable(True)
        self._advancedButton.setToolTip(self.tr(
            'How the planes combine and which whole cells stay; type the '
            'normal and a point on the plane, or turn the normal by angles'))
        self._advancedButton.setAccessibleName(
            self.tr('More section settings'))
        outer = QWidget()
        column = QVBoxLayout(outer)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(GAP_TIGHT)
        column.addWidget(self._row(None, self._advancedButton,
                                   name='sectionMoreRow'))
        pane = QWidget()
        pane.setObjectName('sectionMorePane')
        paneColumn = QVBoxLayout(pane)
        paneColumn.setContentsMargins(0, 0, 0, 0)
        paneColumn.setSpacing(GAP)
        paneColumn.addWidget(self._buildPieces())
        paneColumn.addWidget(self._buildAdvanced())
        pane.setVisible(False)
        self._morePane = pane
        column.addWidget(pane)
        return outer

    def _moreToggled(self, shown: bool) -> None:
        self._morePane.setVisible(bool(shown))
        self._advanced.setVisible(bool(shown))

    def isMoreShown(self) -> bool:
        return not self._morePane.isHidden()

    def _buildAdvanced(self):
        """Absolute entry: a point on the plane, the normal, relative turns."""
        widget = QWidget()
        widget.setObjectName('sectionAdvancedPane')
        # Plan 45 L (P4): one row per quantity; a triple of coordinates is
        # one control.
        grid = QVBoxLayout(widget)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setSpacing(GAP_TIGHT)

        self._originFields = [_field(96) for _ in range(3)]
        self._normalFields = [_field(96) for _ in range(3)]
        for axis, edit in zip('XYZ', self._originFields):
            edit.setAccessibleName(self.tr('Point on plane {0}').format(axis))
        for axis, edit in zip('XYZ', self._normalFields):
            edit.setAccessibleName(self.tr('Normal {0}').format(axis))

        originRow = QHBoxLayout()
        originRow.setContentsMargins(0, 0, 0, 0)
        for edit in self._originFields:
            originRow.addWidget(edit)
        self._pointUnit = QLabel()
        originRow.addWidget(self._pointUnit)
        # DP-9178. Over the boxes, as Normal is: a coordinate was cut too.
        grid.addWidget(self._row(None, QLabel(self.tr('Point'))))
        grid.addWidget(self._row(None, originRow, stretch=False))

        # VI10 (F2d). A relative move: type how far, press Enter, the plane
        # goes there and the box clears.
        deltaRow = QHBoxLayout()
        deltaRow.setContentsMargins(0, 0, 0, 0)
        self._deltaFields = [_field(56) for _ in range(3)]
        for axis, edit in zip('xyz', self._deltaFields):
            edit.setObjectName('sectionDelta' + axis.upper())
            edit.setAccessibleName(
                self.tr('Move plane by Δ{0}').format(axis))
            edit.setPlaceholderText('Δ' + axis)
            edit.setToolTip(self.tr(
                'Move the plane by this distance along {0}. Press Enter: '
                'the box clears.').format(axis.upper()))
            deltaRow.addWidget(edit)
        self._deltaUnit = QLabel()
        deltaRow.addWidget(self._deltaUnit)
        grid.addWidget(self._row(self.tr('Move by'), deltaRow))

        normalRow = QHBoxLayout()
        normalRow.setContentsMargins(0, 0, 0, 0)
        for edit in self._normalFields:
            normalRow.addWidget(edit)
        # DP-9178. The caption over the boxes: beside them the sign of a
        # normal or of an equation's term was cut off.
        grid.addWidget(self._row(None, QLabel(self.tr('Normal'))))
        grid.addWidget(self._row(None, normalRow, stretch=False))

        self._tiltField = _field(56)
        self._tiltField.setText(_NO_TURN)
        self._tiltField.setAccessibleName(self.tr('Tilt angle'))
        self._tiltField.setToolTip(self.tr(
            'Tilt: degrees about the plane\'s first in-plane axis '
            '(right-handed), applied first'))
        self._turnField = _field(56)
        self._turnField.setText(_NO_TURN)
        self._turnField.setAccessibleName(self.tr('Turn angle'))
        self._turnField.setToolTip(self.tr(
            'Degrees about the plane\'s second in-plane axis (right-handed), '
            'applied second'))
        self._rotateButton = QPushButton(self.tr('Turn normal'))
        self._rotateButton.setObjectName('sectionTurnNormal')
        self._rotateButton.setToolTip(self.tr(
            'Turn the normal by these angles about the point on the plane'))
        # DP-1103: the unit follows its box as everywhere else (DP-164).
        tilt = QHBoxLayout()
        tilt.setContentsMargins(0, 0, 0, 0)
        tilt.addWidget(QLabel(self.tr('tilt')))
        tilt.addWidget(self._tiltField)
        tilt.addWidget(UnitLabel('deg'))
        turn = QHBoxLayout()
        turn.setContentsMargins(0, 0, 0, 0)
        turn.addWidget(QLabel(self.tr('then')))
        turn.addWidget(self._turnField)
        turn.addWidget(UnitLabel('deg'))
        grid.addWidget(self._row(self.tr('Turn'), tilt, turn))
        grid.addWidget(self._row(QLabel(''), self._rotateButton))

        # VI10 (F3b). How see-through the sheet is.
        opacityRow = QHBoxLayout()
        opacityRow.setContentsMargins(0, 0, 0, 0)
        self._sheetOpacity = QSlider(Qt.Orientation.Horizontal)
        self._sheetOpacity.setObjectName('sectionSheetOpacity')
        self._sheetOpacity.setRange(0, MAX_SHEET_PERCENT)
        self._sheetOpacity.setValue(DEFAULT_SHEET_PERCENT)
        self._sheetOpacity.setAccessibleName(self.tr('Sheet opacity'))
        self._sheetOpacity.setToolTip(self.tr(
            'How solid the plane sheet is drawn, from 0 to {0} %. The sheet '
            'is not a cut: the mesh behind it is the subject.').format(
                MAX_SHEET_PERCENT))
        self._sheetOpacityValue = QLabel(
            '{0} %'.format(DEFAULT_SHEET_PERCENT))
        opacityRow.addWidget(self._sheetOpacity, 1)
        opacityRow.addWidget(self._sheetOpacityValue)
        grid.addWidget(self._row(self.tr('Sheet'), opacityRow, stretch=False))

        # Plan 42 SG12 (was the Gmsh Clip tab). The same plane as an equation
        # a x + b y + c z + d = 0; the side a x + b y + c z + d >= 0 stays.
        equationRows = [QHBoxLayout(), QHBoxLayout()]
        for row in equationRows:
            row.setContentsMargins(0, 0, 0, 0)
        self._equationFields = [_field(120) for _ in range(4)]
        for letter, edit in zip('abcd', self._equationFields):
            edit.setObjectName('sectionEquation' + letter.upper())
            edit.setAccessibleName(self.tr('Plane equation {0}').format(letter))
            edit.setPlaceholderText(letter)
            edit.setToolTip(self.tr(
                'The plane equation a x + b y + c z + d = 0. The side where '
                'a x + b y + c z + d is not negative stays. d is in the '
                'unit beside the point.'))
            equationRows['abcd'.index(letter) // 2].addWidget(edit)
        grid.addWidget(self._row(None, QLabel(self.tr('Equation'))))
        for row in equationRows:
            grid.addWidget(self._row(None, row, stretch=False))

        self._referenceLabel = QLabel()
        self._referenceLabel.setObjectName('sectionReference')
        self._referenceLabel.setToolTip(self.tr(
            'The offset is measured from this point, fixed when the section '
            'was made'))
        self._referenceLabel.setWordWrap(True)
        grid.addWidget(self._referenceLabel)

        widget.setVisible(False)
        self._advanced = widget
        return widget

    def _buildStatus(self):
        """Plan 37 UF6. What the section on screen is, and the one way on.

        A boundary-only preview cut by a plane looked like a section through
        cells. The line here says which picture it is (the words are
        `core.section.notices`), and on a boundary-only preview offers the
        full volume -- never loaded by raising a plane, only from here.
        UF10 adds "Load cells for the cut": only the cells the planes meet,
        cut exactly in the mesh worker, without loading the whole volume.
        """
        widget = QWidget()
        column = QVBoxLayout(widget)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(GAP_TIGHT)
        self._statusLabel = QLabel()
        self._statusLabel.setObjectName('sectionStatus')
        self._statusLabel.setWordWrap(True)
        self._statusLabel.setAccessibleName(self.tr('Section status'))
        self._loadVolumeButton = QPushButton(self.tr('Load full volume'))
        self._loadVolumeButton.setObjectName('sectionLoadVolume')
        self._loadVolumeButton.setVisible(False)
        self._loadVolumeButton.clicked.connect(self._loadVolumeClicked)
        self._loadCellsButton = QPushButton(self.tr('Load cells for the cut'))
        self._loadCellsButton.setObjectName('sectionLoadCells')
        self._loadCellsButton.setToolTip(self.tr(
            'Cut only the cells the planes meet, exactly, without loading '
            'the whole volume'))
        self._loadCellsButton.setVisible(False)
        self._loadCellsButton.clicked.connect(self._loadCellsClicked)
        self._cancelButton = QPushButton(self.tr('Cancel'))
        self._cancelButton.setObjectName('sectionCancel')
        self._cancelButton.setToolTip(self.tr(
            'Stop working out this section; the previous one stays'))
        self._cancelButton.setVisible(False)
        self._cancelButton.clicked.connect(self.cancelSectionRequested)
        column.addWidget(self._statusLabel)
        column.addWidget(self._row(
            None, self._cancelButton, self._loadCellsButton,
            self._loadVolumeButton, name='sectionStatusActions'))
        return widget

    def _buildColour(self):
        """Plan 37 UF9. *Colour cut by*: quality, cell type, refinement
        level or region, read per cell -- a choice with no values here is
        disabled and says why, never drawn as zeros."""
        self._colourBox = QComboBox()
        self._colourBox.setObjectName('sectionColourBy')
        self._colourBox.setAccessibleName(self.tr('Colour cut by'))
        for item in section_colour.CHOICES:
            self._colourBox.addItem(self.tr(item.label), item.key)
        _fitCombo(self._colourBox)
        self._colourBox.currentIndexChanged.connect(self._colourPicked)
        self._colourLegend = QLabel()
        self._colourLegend.setObjectName('sectionColourLegend')
        self._colourLegend.setWordWrap(True)
        self._colourLegend.setAccessibleName(self.tr('Colour legend'))
        # VI10b (F2h). Rescale to this cut, and which range the scale holds.
        self._rescaleButton = QPushButton(self.tr('Rescale to cut'))
        self._rescaleButton.setObjectName('sectionRescale')
        self._rescaleButton.setToolTip(self.tr(
            'Fit the colour scale to the cells on screen now'))
        self._scaleBox = QComboBox()
        self._scaleBox.setObjectName('sectionColourScale')
        self._scaleBox.setAccessibleName(self.tr('Colour scale'))
        scaleTips = {
            ScalePolicy.WHOLE: 'The range of the whole mesh where it is '
                               'known (the exact cut knows only the cut).',
            ScalePolicy.CUT: 'The range of the cells on screen, refitted as '
                             'the plane moves.',
            ScalePolicy.FIXED: 'Hold the range as it is until Rescale to '
                               'cut is pressed.'}
        for member, text in SCALE_LABELS.items():
            self._scaleBox.addItem(self.tr(text), member)
            self._scaleBox.setItemData(
                self._scaleBox.count() - 1, self.tr(scaleTips[member]),
                Qt.ItemDataRole.ToolTipRole)
        self._scaleBox.setCurrentIndex(
            self._scaleBox.findData(ScalePolicy.CUT))
        outer = QWidget()
        column = QVBoxLayout(outer)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(GAP_TIGHT)
        column.addWidget(self._row(self.tr('Colour by'), self._colourBox,
                                   stretch=False, name='sectionColourRow'))
        column.addWidget(self._colourLegend)
        column.addWidget(self._row(self.tr('Scale'), self._scaleBox,
                                   self._rescaleButton,
                                   name='sectionScaleRow'))
        return outer

    def _colourPicked(self, index):
        key = self._colourBox.itemData(index)
        if key is not None:
            self.colourChanged.emit(str(key))

    def colourKey(self) -> str:
        return str(self._colourBox.currentData() or section_colour.NONE)

    def setColourKey(self, key: str):
        index = self._colourBox.findData(key)
        if index >= 0 and index != self._colourBox.currentIndex():
            self._colourBox.blockSignals(True)
            self._colourBox.setCurrentIndex(index)
            self._colourBox.blockSignals(False)

    def offerGmshColours(self, offer: bool):
        """List the Gmsh measures, or not (Plan 42 SG6)."""
        view = self._colourBox.view()
        for index in range(self._colourBox.count()):
            try:
                view.setRowHidden(index, bool(
                    not offer and section_colour.choice(
                        self._colourBox.itemData(index)).gmsh))
            except (AttributeError, KeyError):
                pass

    def showEvent(self, event):
        super().showEvent(event)
        self.shown.emit()

    def setColourChoices(self, states: dict, offerGmsh: bool = True):
        """*states*: {key: (allowed, reason)}; a refused choice is disabled
        with its reason as the tooltip. Plan 42 SG6: with *offerGmsh*
        ``False`` (the mesh on screen carries no Gmsh measures) the Gmsh
        choices are not listed at all."""
        self.offerGmshColours(offerGmsh)
        for index in range(self._colourBox.count()):
            key = self._colourBox.itemData(index)
            allowed, reason = states.get(key, (True, ''))
            set_item_enabled(self._colourBox, index, bool(allowed))
            self._colourBox.setItemData(index, reason or None,
                                        Qt.ItemDataRole.ToolTipRole)

    def colourChoiceState(self, key: str):
        """``(enabled, tooltip)`` of the choice *key*."""
        index = self._colourBox.findData(key)
        enabled = item_enabled(self._colourBox, index)
        tip = self._colourBox.itemData(index, Qt.ItemDataRole.ToolTipRole)
        return bool(enabled), tip or ''

    def setColourLegend(self, text: str, tooltip: str = ''):
        self._colourLegend.setText(text)
        self._colourLegend.setToolTip(tooltip)

    def colourLegend(self) -> str:
        return self._colourLegend.text()

    # -- UF11: compare the kept stages ------------------------------------ #

    def setCompareGmsh(self, gmsh: bool):
        """Plan 42 SG6. Offer the passes of the Gmsh session (``True``) or
        the snappy stages (``False``): one list, rebuilt for the mesh on
        screen, with each family's own ticks to start from."""
        gmsh = bool(gmsh)
        if gmsh == getattr(self, '_compareGmsh', None):
            return
        for box in self._compareBoxes.values():
            self._compareGrid.removeWidget(box)
            box.deleteLater()
        self._compareBoxes = {}
        # Plan 45 L (P4): three stages to a row.
        position = 0
        for stage, label, ticked in stage_compare.stage_list(gmsh):
            box = QCheckBox(self.tr(label))
            box.setObjectName(('sectionCompareGmsh' + label) if gmsh else
                              'sectionCompare' + stage[0].upper() + stage[1:])
            box.setChecked(ticked)
            box.setToolTip(self.tr(
                'Cut the kept {0} {1} with the same planes').format(
                    self.tr(label),
                    self.tr('pass of the Gmsh session') if gmsh
                    else self.tr('snapshot')))
            self._compareBoxes[stage] = box
            self._compareGrid.addWidget(box, position // 3, position % 3)
            position += 1
        self._compareGmsh = gmsh

    def _buildCompare(self):
        widget = QWidget()
        column = QVBoxLayout(widget)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(GAP_TIGHT)
        caption = QLabel(self.tr('Compare stages'))
        stages = QWidget()
        stages.setObjectName('sectionCompareStages')
        self._compareGrid = QGridLayout(stages)
        self._compareGrid.setContentsMargins(0, 0, 0, 0)
        self._compareGrid.setHorizontalSpacing(GAP)
        self._compareGrid.setVerticalSpacing(GAP_TIGHT)
        self._compareBoxes = {}
        self._compareGmsh = None
        self.setCompareGmsh(False)
        self._compareButton = QPushButton(self.tr('Compare'))
        self._compareButton.setObjectName('sectionCompare')
        self._compareButton.setToolTip(self.tr(
            'Cut the kept snapshot of each ticked stage with these planes and '
            'show them side by side with one legend. A stage with no kept '
            'snapshot is listed as unavailable — never the current mesh.'))
        self._compareClearButton = QPushButton(self.tr('Clear'))
        self._compareClearButton.setObjectName('sectionCompareClear')
        self._compareClearButton.setToolTip(
            self.tr('Take the stage comparison down'))
        self._compareClearButton.setEnabled(False)
        self._compareResults = QLabel()
        self._compareResults.setObjectName('sectionCompareResults')
        self._compareResults.setWordWrap(True)
        self._compareResults.setAccessibleName(
            self.tr('Stage comparison results'))
        self._compareResults.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse)
        self._compareResults.setVisible(False)
        self._compareLegend = QLabel()
        self._compareLegend.setObjectName('sectionCompareLegend')
        self._compareLegend.setWordWrap(True)
        self._compareLegend.setAccessibleName(
            self.tr('Stage comparison legend'))
        self._compareLegend.setVisible(False)
        #: Plan 37 UF11: a comparison cut at planes since moved says so.
        self._compareStale = QLabel(self.tr(
            'Plane moved — compare again to update.'))
        self._compareStale.setObjectName('sectionCompareStale')
        self._compareStale.setWordWrap(True)
        self._compareStale.setAccessibleName(
            self.tr('Stage comparison is out of date'))
        self._compareStale.setVisible(False)
        self._compareStaleState = False
        column.addWidget(caption)
        column.addWidget(stages)
        column.addWidget(self._row(
            None, self._compareButton, self._compareClearButton,
            name='sectionCompareActions'))
        column.addWidget(self._compareStale)
        column.addWidget(self._compareResults)
        column.addWidget(self._compareLegend)
        self._compareButton.clicked.connect(self._compareClicked)
        self._compareClearButton.clicked.connect(self.compareCleared.emit)
        return widget

    def _activeCompareBoxes(self):
        return self._compareBoxes

    def compareStages(self) -> list[str]:
        return [stage for stage, box in self._activeCompareBoxes().items()
                if box.isChecked()]

    def setCompareStages(self, stages):
        for stage, box in self._activeCompareBoxes().items():
            box.setChecked(stage in stages)

    def _compareClicked(self):
        stages = self.compareStages()
        if not stages:
            self.setCompareResults([self.tr('Tick a stage to compare.')])
            return
        self.compareRequested.emit(stages)

    def setCompareResults(self, lines, legend='', busy=False, shown=False):
        """*lines*: one per stage (its label, or why it is unavailable)."""
        text = '\n'.join(lines)
        self._compareResults.setText(project_unit.in_text(text))
        self._compareResults.setVisible(bool(text))
        self._compareLegend.setText(legend)
        self._compareLegend.setVisible(bool(legend))
        enable_in_place(self._compareButton, not busy)
        enable_in_place(self._compareClearButton,
                        bool(shown or text) and not busy)

    def setCompareStale(self, stale: bool):
        """Say the comparison on screen was cut at planes that have moved
        since (or take that back), and offer *Compare again*."""
        stale = bool(stale)
        self._compareStaleState = stale
        self._compareStale.setVisible(stale)
        self._compareButton.setText(
            self.tr('Compare again') if stale else self.tr('Compare'))
        self._compareButton.setToolTip(
            self.tr('The planes moved after this comparison was cut: cut the '
                    'kept snapshots again at the planes as they are now.')
            if stale else self.tr(
                'Cut the kept snapshot of each ticked stage with these planes '
                'and show them side by side with one legend. A stage with no '
                'kept snapshot is listed as unavailable — never the current '
                'mesh.'))

    def isCompareStale(self) -> bool:
        return self._compareStaleState

    def compareResults(self) -> list[str]:
        text = self._compareResults.text()
        return text.split('\n') if text else []

    def compareLegend(self) -> str:
        return self._compareLegend.text()

    # -- UF11: a frozen cell layer ---------------------------------------- #

    def _buildFreeze(self):
        widget = QWidget()
        column = QVBoxLayout(widget)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(GAP_TIGHT)
        self._freezeButton = QPushButton(self.tr('Freeze cells'))
        self._freezeButton.setObjectName('sectionFreeze')
        self._freezeButton.setToolTip(self.tr(
            'Keep the cells the loaded cut shows on screen while the planes '
            'move. They belong to this mesh: after a re-mesh they are shown '
            'from the kept snapshot of this mesh, or not at all.'))
        self._unfreezeButton = QPushButton(self.tr('Unfreeze'))
        self._unfreezeButton.setObjectName('sectionUnfreeze')
        self._unfreezeButton.setToolTip(self.tr('Let the frozen cells go'))
        self._unfreezeButton.setEnabled(False)
        self._frozenNote = QLabel()
        self._frozenNote.setObjectName('sectionFrozenNote')
        self._frozenNote.setWordWrap(True)
        self._frozenNote.setAccessibleName(self.tr('Frozen cells'))
        self._frozenNote.setVisible(False)
        column.addWidget(self._row(
            None, self._freezeButton, self._unfreezeButton,
            name='sectionFreezeRow'))
        column.addWidget(self._frozenNote)
        self._freezeButton.clicked.connect(self.freezeRequested.emit)
        self._unfreezeButton.clicked.connect(self.unfreezeRequested.emit)
        return widget

    def setFrozenState(self, note='', frozen=False):
        """*note*: what is frozen and where it is drawn from, or why the
        freeze was refused or let go."""
        self._frozenNote.setText(note)
        self._frozenNote.setVisible(bool(note))
        self._unfreezeButton.setEnabled(bool(frozen))

    def frozenNote(self) -> str:
        return self._frozenNote.text()

    def _buildFooter(self):
        """Live, Clear, Apply: under both tabs (Plan 45 L)."""
        widget = QWidget()
        widget.setObjectName('sectionFooter')
        column = QVBoxLayout(widget)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(GAP_TIGHT)

        self._live = QCheckBox(self.tr('Live'))
        self._live.setObjectName('sectionLive')
        self._live.setChecked(True)
        self._live.setToolTip(self.tr(
            'Re-cut while the handle is dragged. Large meshes fall back to '
            'updating when the drag ends, and say so here.'))
        self._liveNote = QLabel()
        self._liveNote.setObjectName('sectionLiveNote')
        self._liveNote.setWordWrap(True)
        self._liveNote.setVisible(False)
        self._clearButton = QPushButton(self.tr('Clear'))
        self._clearButton.setObjectName('sectionClear')
        self._clearButton.setToolTip(self.tr('Turn every plane off'))
        self._applyButton = QPushButton(self.tr('Apply'))
        self._applyButton.setObjectName('sectionApply')
        self._applyButton.setToolTip(
            self.tr('Re-cut now. Only needed when Live is off.'))

        row = self._row(None, self._live, stretch=False,
                        name='sectionFooterRow')
        strip = row.layout()
        strip.addStretch(1)
        strip.addWidget(self._clearButton)
        strip.addWidget(self._applyButton)
        column.addWidget(row)
        column.addWidget(self._liveNote)
        return widget

    # -- public state ------------------------------------------------------ #

    def mode(self) -> SectionMode:
        return self._modeBox.currentData()

    def setMode(self, mode: SectionMode):
        index = self._modeBox.findData(mode)
        if index >= 0:
            self._modeBox.setCurrentIndex(index)

    def cutType(self) -> CutType:
        return CutType.SLICE if self.mode() is SectionMode.SLICE \
            else CutType.CLIP

    def isCrinkle(self) -> bool:
        return self.mode() is SectionMode.CLIP_WHOLE_CELLS

    # -- VI10b: how the planes combine, the whole-cell rule, solo, scale --- #

    def combine(self) -> Combine:
        return self._combineBox.currentData()

    def setCombine(self, combine):
        index = self._combineBox.findData(Combine(combine))
        if index >= 0:
            self._combineBox.setCurrentIndex(index)

    def cellRule(self) -> CellRule:
        return self._ruleBox.currentData()

    def setCellRule(self, rule):
        index = self._ruleBox.findData(CellRule(rule))
        if index >= 0:
            self._ruleBox.setCurrentIndex(index)

    def scalePolicy(self) -> ScalePolicy:
        return self._scaleBox.currentData()

    def setScalePolicy(self, policy):
        """Show *policy* on the box without asking for it again."""
        index = self._scaleBox.findData(ScalePolicy(policy))
        if index >= 0 and index != self._scaleBox.currentIndex():
            self._scaleBox.blockSignals(True)
            self._scaleBox.setCurrentIndex(index)
            self._scaleBox.blockSignals(False)

    def soloIndex(self):
        """The plane shown on its own, or None."""
        return self._solo

    def setSolo(self, index):
        """Show only plane *index* (None: all the enabled planes)."""
        if index is not None and not (
                0 <= index < len(self._planes)
                and self._planes[index].enabled
                and len(self.enabledPlanes()) > 1):
            index = None
        if index == self._solo:
            self._syncFromState()
            return
        self._solo = index
        self._syncFromState()
        self._emitChanged()

    def effectivePlanes(self) -> list[SectionPlaneState]:
        """The planes that cut: the solo plane alone, else every enabled one."""
        if self._solo is not None and self._solo < len(self._planes) \
                and self._planes[self._solo].enabled:
            return [self._planes[self._solo]]
        return self.enabledPlanes()

    def _soloToggled(self, index, checked):
        if self._updating:
            return
        self.setSolo(index if checked else None)

    def _combineEnabled(self):
        """``(enabled, why not)`` for the combine selector."""
        if not self.mode().clips:
            return False, self.tr(
                'Planes combine in Clip and Clip by whole cells.')
        if len(self.enabledPlanes()) < 2:
            return False, self.tr('Turn on a second plane to combine them.')
        if self._solo is not None:
            return False, self.tr('One plane is shown on its own.')
        return True, ''

    def _syncPieces(self):
        enabled, why = self._combineEnabled()
        self._combineBox.setEnabled(enabled)
        self._combineBox.setToolTip(why or self.tr(
            'What several planes keep when they are all on.'))
        clips = self.mode().clips
        count = len(self.enabledPlanes())
        sides = clips and 1 <= count <= 6 and self._solo is None
        for button, text in ((self._largerButton, self.tr('larger')),
                             (self._smallerButton, self.tr('smaller'))):
            button.setEnabled(sides)
            button.setToolTip(
                self.tr('Set the kept side of every plane so the {0} piece '
                        'stays. Flip still overrides afterwards.').format(text)
                if sides else self.tr(
                    'Choose Clip or Clip by whole cells, with one to six '
                    'planes on and none shown alone.'))
        ruled = self.mode() in (SectionMode.CLIP_WHOLE_CELLS,
                                SectionMode.CUT_CELLS)
        self._ruleBox.setEnabled(ruled)
        self._ruleBox.setToolTip(
            self.tr('Which whole cells stay when a plane passes through '
                    'them.') if ruled else self.tr(
                'The rule applies to Clip by whole cells and Cut cells.'))

    def isLive(self) -> bool:
        return self._live.isChecked()

    def dragAxis(self):
        return self._dragAxis.currentData()

    def isLocked(self) -> bool:
        return self._lock.isChecked()

    def setLocked(self, locked: bool):
        self._lock.setChecked(bool(locked))

    def activeIndex(self) -> int:
        return self._active

    def planes(self) -> list[SectionPlaneState]:
        return self._planes

    def enabledPlanes(self) -> list[SectionPlaneState]:
        return [plane for plane in self._planes if plane.enabled]

    def gizmoIndexes(self) -> list[int]:
        return [index for index, button in enumerate(self._gizmoButtons)
                if button.isChecked() and index < len(self._planes)]

    def sheetIndexes(self) -> list[int]:
        """VI10. The planes whose sheet is drawn (with their handle)."""
        return [index for index, plane in enumerate(self._planes)
                if plane.enabled and plane.surface_visible]

    def sheetOpacity(self) -> float:
        """VI10. The sheet's opacity as a fraction (0 to 0.5)."""
        return self._sheetOpacity.value() / 100.0

    def setSheetOpacity(self, fraction: float):
        self._sheetOpacity.setValue(int(round(float(fraction) * 100.0)))

    def setHandleVisible(self, index: int, visible: bool):
        """VI10. Show or hide a plane's handle; the choice is kept."""
        if 0 <= index < len(self._planes):
            self._planes[index].handle_visible = bool(visible)
            self._gizmoButtons[index].setChecked(
                bool(visible) and self._planes[index].enabled)

    def toggleActiveHandle(self) -> bool:
        """VI10 (F3c). The H key: hide or show the selected plane's handle."""
        plane = self._activePlane()
        if not plane.enabled:
            return False
        self.setHandleVisible(self._active, not plane.handle_visible)
        return True

    def isHintShown(self) -> bool:
        return not self._planeHint.isHidden()

    def isLookingAlong(self) -> bool:
        return self._lookButton.isChecked()

    def setLookingAlong(self, looking: bool):
        """Show *looking* on the toggle without asking for it again."""
        self._lookButton.blockSignals(True)
        try:
            self._lookButton.setChecked(bool(looking))
        finally:
            self._lookButton.blockSignals(False)

    def stepChoice(self) -> str:
        return self._stepChoice.currentData()

    def typedStep(self) -> str:
        return self._stepEdit.text()

    def setStepProvider(self, provider):
        """*provider(plane)* gives the cell-scale step in metres, or None."""
        self._stepProvider = provider
        self._gestureStep = None

    def setBounds(self, bounds):
        """Give the panel a model to place planes against.

        Until this arrives the position slider has no scale to work in, so the
        controls stay disabled with a reason rather than pretending.
        """
        self._bounds = bounds
        self._gestureStep = None
        if bounds is not None:
            centre = _middle(bounds)
            for plane in self._planes:
                if not plane.isPlaced():
                    plane.placeAt(centre)
        self.setEnabled(bounds is not None)
        self.setToolTip('' if bounds is not None
                        else self.tr('Nothing is loaded to cut yet.'))
        self._syncFromState()

    def setPlaneGeometry(self, index, origin, normal):
        """Adopt a drag: called when the gizmo moves the plane in the viewport."""
        if not 0 <= index < len(self._planes):
            return
        plane = self._planes[index]
        try:
            plane.normal = [float(value) for value in normal]
        except ValueError:
            pass
        plane.origin = [float(value) for value in origin]
        self._gestureStep = None
        self._retireHint()
        self._syncFromState()

    def stepFound(self):
        """A step that was being worked out off the GUI thread has arrived
        (VI14 LIVE-V): forget the one kept meanwhile and say the new one."""
        if self._stepHeld:
            return
        self._gestureStep = None
        self._syncFromState()

    def holdStep(self, held: bool):
        """Hold the step note while a handle is dragged; letting go finds
        the step at the plane's new position."""
        held = bool(held)
        if held == self._stepHeld:
            return
        self._stepHeld = held
        if not held:
            self._gestureStep = None
            self._syncFromState()

    def isStepHeld(self) -> bool:
        return self._stepHeld

    def setDegradedNote(self, text: str):
        """Say on the control when live update has stepped down to on-release."""
        self._liveNote.setText(project_unit.in_text(text))
        self._liveNote.setVisible(bool(text))

    def degradedNote(self) -> str:
        return self._liveNote.text()

    def setSectionStatus(self, notices, explanation=''):
        """Plan 37 UF6. Say what the section on screen is (``[]``: nothing)."""
        self._statusLabel.setText(' · '.join(notices))
        self._statusLabel.setToolTip(explanation)

    def sectionStatus(self) -> str:
        return self._statusLabel.text()

    # -- Plan 48 PA1: what the local API reaches ---------------------------- #

    #: The drag-axis combo's entries by the name the API uses.
    DRAG_AXIS_KEYS = {'free': None, 'x': 0, 'y': 1, 'z': 2,
                      'normal': AXIS_NORMAL}

    def selectPlane(self, index: int) -> None:
        """Choose plane *index* (its radio button)."""
        if not 0 <= int(index) < len(self._planes):
            raise ValueError('the section has no plane %d' % index)
        self._selectPlane(int(index))

    def flipActive(self) -> None:
        """The Flip button: keep the other side of the active plane."""
        self._flip()

    def setDragAxisKey(self, key: str) -> None:
        """The Drag combo, by name: free, x, y, z or normal."""
        if key not in self.DRAG_AXIS_KEYS:
            raise ValueError('the drag axes are ' + ', '.join(self.DRAG_AXIS_KEYS))
        position = self._dragAxis.findData(self.DRAG_AXIS_KEYS[key])
        if position >= 0:
            self._dragAxis.setCurrentIndex(position)

    def dragAxisKey(self) -> str:
        data = self._dragAxis.currentData()
        for name, value in self.DRAG_AXIS_KEYS.items():
            if value == data:
                return name
        return 'free'

    def setStepChoice(self, choice: str) -> None:
        """The Step combo: ``cell`` (cell-scale) or ``typed``."""
        position = self._stepChoice.findData(choice)
        if position < 0:
            raise ValueError('the step is cell or typed')
        self._stepChoice.setCurrentIndex(position)

    def setTypedStep(self, text: str) -> None:
        """Type the step and leave the box, as a person does."""
        self._stepEdit.setText(str(text))
        self._stepEdited()

    def readState(self) -> dict:
        """What the panel shows beyond the mode and the plane (Plan 48 PA1)."""
        plane = self._activePlane()
        step, source = self.currentStep()
        return {
            'plane': self._active, 'planes': len(self._planes),
            'enabled_planes': len(self.enabledPlanes()),
            'combine': self.combine().value,
            'cell_rule': self.cellRule().value,
            'solo': self.soloIndex(), 'lock': self.isLocked(),
            'drag_axis': self.dragAxisKey(),
            'step_choice': self.stepChoice(), 'step_text': self.typedStep(),
            'step_m': float(step or 0.0), 'step_source': source,
            'sheet_opacity': self.sheetOpacity(),
            'handle_visible': bool(plane.handle_visible),
            # Plan 48 AG. Each plane row's tick and sheet button, the Scale
            # combo and the Compare stages group.
            'enabled_plane_indexes': [index for index, state
                                      in enumerate(self._planes)
                                      if state.enabled],
            'sheet_visible': bool(plane.surface_visible),
            'sheet_planes': self.sheetIndexes(),
            'colour_scale': self.scalePolicy().value,
            'compare_offered': list(self._activeCompareBoxes()),
            'compare_stages': self.compareStages(),
            'compare_results': self.compareResults(),
            'compare_legend': self.compareLegend(),
            'compare_stale': self.isCompareStale(),
            # DP-9559. The planes list, the saved sections, Freeze cells, the
            # curves, Live and the load buttons.
            'plane_names': self.planeNames(),
            'saved': [name for _id, name in self.savedSections()],
            'saved_shown': (self._savedBox.currentText()
                            if self.currentSavedId() is not None else None),
            'saved_note': self.savedNote(),
            'frozen': self._unfreezeButton.isEnabled(),
            'frozen_note': self.frozenNote(),
            'clip_curves': (self.clipCurves() if self.curvesOffered()
                            else None),
            'live': self.isLive(), 'busy': self.isSectionBusy(),
            'load_offered': [name for name, button in (
                ('volume', self._loadVolumeButton),
                ('cells', self._loadCellsButton),
                ('cancel', self._cancelButton))
                if not button.isHidden() and button.isEnabled()],
            'status': self.sectionStatus()}

    def setSectionBusy(self, busy: bool):
        """Plan 39 VI11. Show *Cancel* while a section is being worked out."""
        self._cancelButton.setVisible(bool(busy))
        self._cancelButton.setEnabled(bool(busy))

    def isSectionBusy(self) -> bool:
        return not self._cancelButton.isHidden()

    def setLoadVolume(self, offered: bool, allowed: bool, reason: str = ''):
        """Offer "Load full volume" (*offered*), refusable with a *reason*."""
        self._loadVolumeButton.setVisible(bool(offered))
        self._loadVolumeButton.setEnabled(bool(offered and allowed))
        self._loadVolumeButton.setToolTip(project_unit.in_text(reason))

    def setLoadCells(self, offered: bool, allowed: bool, reason: str = ''):
        """Plan 37 UF10. Offer "Load cells for the cut", refusable with a
        *reason* (shown as its tooltip)."""
        self._loadCellsButton.setVisible(bool(offered))
        self._loadCellsButton.setEnabled(bool(offered and allowed))
        self._loadCellsButton.setToolTip(reason or self.tr(
            'Cut only the cells the planes meet, exactly, without loading '
            'the whole volume'))

    def _loadCellsClicked(self):
        if self._loadCellsButton.isEnabled():
            self.loadCellsRequested.emit()

    def _loadVolumeClicked(self):
        if self._loadVolumeButton.isEnabled():
            self.loadVolumeRequested.emit()

    def clear(self):
        self._solo = None
        for plane in self._planes:
            plane.enabled = False
        # The hide choices are the user's and outlive the cut (VI10, F3a):
        # only the buttons let go of the handles here, not the planes' flags.
        wasUpdating = self._updating
        self._updating = True
        try:
            for box in self._enableBoxes:
                box.setChecked(False)
            for button in self._gizmoButtons:
                button.setChecked(False)
        finally:
            self._updating = wasUpdating
        self._syncFromState()

    def forgetCase(self) -> None:
        """DP-8168. The planes stood where the last model was, with its mode,
        its colours and its stages, in the section of the next one."""
        colour, scale = self.colourKey(), self.scalePolicy()
        self._updating = True
        told = self.blockSignals(True)      # one word to the tool, at the end
        try:
            self._planes = [SectionPlaneState() for _ in range(DEFAULT_PLANES)]
            self._active, self._solo, self._gestureStep = 0, None, None
            self._asBuilt.putBack()
            for stage, _label, ticked in stage_compare.stage_list(
                    self._compareGmsh):
                self._compareBoxes[stage].setChecked(ticked)
        finally:
            self.blockSignals(told)
            self._updating = False
        self._syncFromState()
        if self.colourKey() != colour:
            self.colourChanged.emit(self.colourKey())
        if self.scalePolicy() != scale:
            self.colourScaleChanged.emit(self.scalePolicy().value)
        self.gizmosChanged.emit()

    def adoptFrom(self, other: 'SectionPanel'):
        """Take another panel's state without echoing a change back at it.

        The dock panel and the viewport overlay are two views of one section,
        not two sections. Mirroring silently is what keeps them from fighting.
        """
        if other is None or other is self:
            return
        self._updating = True
        try:
            theirPlanes = list(other.planes())[:MAX_PLANES]
            del self._planes[len(theirPlanes):]
            while len(self._planes) < len(theirPlanes):
                self._planes.append(SectionPlaneState())
            for mine, theirs in zip(self._planes, theirPlanes):
                if isinstance(theirs, SectionPlaneState):
                    mine.assign(theirs)
                else:
                    mine.enabled = theirs.enabled
                    mine.name = getattr(theirs, 'name', '')
                    mine.origin = list(theirs.origin)
                    mine.normal = list(theirs.normal)
            self._active = min(other.activeIndex(), len(self._planes) - 1)
            self._selectButtons[self._active].setChecked(True)
            mode = getattr(other, 'mode', None)
            self.setMode(mode() if callable(mode)
                         else _modeFor(other.cutType(), other.isCrinkle()))
            self._live.setChecked(other.isLive())
            index = self._dragAxis.findData(other.dragAxis())
            if index >= 0:
                self._dragAxis.setCurrentIndex(index)
            self._lock.setChecked(other.isLocked())
            wanted = set(other.gizmoIndexes())
            for position, (mine, theirs) in enumerate(
                    zip(self._planes, theirPlanes)):
                if mine.enabled and not isinstance(
                        theirs, SectionPlaneState):
                    mine.handle_visible = position in wanted
            for position, button in enumerate(self._gizmoButtons):
                button.setChecked(position in wanted)
            if hasattr(other, 'combine'):
                self.setCombine(other.combine())
                self.setCellRule(other.cellRule())
                self.setScalePolicy(other.scalePolicy())
                self._solo = other.soloIndex()
            if isinstance(other, SectionPanel):
                self._curvesBox.setChecked(other.clipCurves())
                self._curvesBox.setVisible(other.curvesOffered())
            sheet = getattr(other, 'sheetOpacity', None)
            if callable(sheet):
                self._sheetOpacity.setValue(int(round(sheet() * 100.0)))
            if isinstance(other, SectionPanel):
                self._hintRetired = other._hintRetired
                self._stepChoice.setCurrentIndex(
                    self._stepChoice.findData(other.stepChoice()))
                self._stepEdit.setText(other.typedStep())
                self.setLookingAlong(other.isLookingAlong())
        finally:
            self._updating = False
        self._syncFromState()

    # -- wiring ------------------------------------------------------------ #

    def _connectSignalsSlots(self):
        self._modeBox.currentIndexChanged.connect(self._emitChanged)
        # Keep larger/smaller and the whole-cell rule depend on the mode:
        # a Slice left them live, and a press did nothing.
        self._modeBox.currentIndexChanged.connect(
            lambda *_args: self._syncPieces())
        self._combineBox.currentIndexChanged.connect(self._emitChanged)
        self._ruleBox.currentIndexChanged.connect(self._emitChanged)
        self._curvesBox.toggled.connect(self._emitChanged)
        for edit in self._equationFields:
            edit.editingFinished.connect(self._equationEdited)
        self._largerButton.clicked.connect(
            lambda: self.keepPieceRequested.emit(Prefer.LARGER.value))
        self._smallerButton.clicked.connect(
            lambda: self.keepPieceRequested.emit(Prefer.SMALLER.value))
        self._soloGroup.idToggled.connect(self._soloToggled)
        self._scaleBox.currentIndexChanged.connect(self._scalePicked)
        self._rescaleButton.clicked.connect(self.rescaleRequested)
        self._applyButton.clicked.connect(self.sectionChanged)
        self._clearButton.clicked.connect(self._clearClicked)
        self._live.toggled.connect(lambda _checked: self.setDegradedNote(''))
        self._dragAxis.currentIndexChanged.connect(
            lambda _index: self.gizmosChanged.emit())
        self._lock.toggled.connect(self._lockToggled)
        self._viewNormalButton.clicked.connect(self.viewNormalRequested)
        self._flipButton.clicked.connect(self._flip)
        self._lookButton.toggled.connect(self.lookAlongRequested)
        self._advancedButton.toggled.connect(self._moreToggled)
        self._snapCentre.clicked.connect(self._snapToCentre)
        self._snapOrigin.clicked.connect(self._snapToOrigin)
        self._positionSlider.valueChanged.connect(self._positionChanged)
        self._positionSlider.sliderReleased.connect(self.positionReleased)
        self._offsetEdit.editingFinished.connect(self._offsetEdited)
        self._stepDown.clicked.connect(lambda: self.nudge(-1))
        self._stepUp.clicked.connect(lambda: self.nudge(+1))
        self._stepChoice.currentIndexChanged.connect(self._stepChoiceChanged)
        self._stepEdit.editingFinished.connect(self._stepEdited)
        self._rotateButton.clicked.connect(self._rotate)
        self._selectGroup.idClicked.connect(self._selectPlane)
        self._nameEdit.editingFinished.connect(self._nameEdited)
        self._savedBox.currentIndexChanged.connect(self._savedPicked)
        self._saveButton.clicked.connect(self._saveClicked)
        self._deleteSavedButton.clicked.connect(self._deleteSavedClicked)
        self._addPlaneButton.clicked.connect(lambda: self.addPlane())
        self._deletePlaneButton.clicked.connect(lambda: self.deletePlane())
        self._gizmoGroup.idToggled.connect(self._gizmoToggled)
        self._sheetGroup.idToggled.connect(self._sheetToggled)
        self._sheetOpacity.valueChanged.connect(self._sheetOpacityChanged)
        for axis, edit in enumerate(self._deltaFields):
            edit.editingFinished.connect(lambda a=axis: self._deltaEdited(a))

        for index, box in enumerate(self._enableBoxes):
            box.toggled.connect(
                lambda checked, i=index: self._planeToggled(i, checked))
        for axis, button in enumerate(self._axisButtons):
            button.clicked.connect(lambda _c=False, a=axis: self._setAxis(a))
        for axis, edit in enumerate(self._originFields):
            edit.editingFinished.connect(
                lambda a=axis: self._originEdited(a))
        for axis, edit in enumerate(self._normalFields):
            edit.editingFinished.connect(
                lambda a=axis: self._normalEdited(a))

    def _scalePicked(self, index):
        member = self._scaleBox.itemData(index)
        if member is not None:
            self.colourScaleChanged.emit(member.value)

    def _emitChanged(self, *_args):
        if not self._updating:
            self.sectionChanged.emit()

    def _lockToggled(self, _checked):
        if not self._updating:
            self.gizmosChanged.emit()

    def _clearClicked(self):
        self.clear()
        self.sectionChanged.emit()
        self.gizmosChanged.emit()
        self.cleared.emit()

    def _gizmoToggled(self, index, checked):
        """The ◈ was pressed (or the state set it): a preference of the plane."""
        if not self._updating and index < len(self._planes):
            self._planes[index].handle_visible = bool(checked)
        self.gizmosChanged.emit()

    def _sheetToggled(self, index, checked):
        if not self._updating and index < len(self._planes):
            self._planes[index].surface_visible = bool(checked)
        self.gizmosChanged.emit()

    def _sheetOpacityChanged(self, value):
        self._sheetOpacityValue.setText('{0} %'.format(value))
        if not self._updating:
            self.gizmosChanged.emit()

    def _deltaEdited(self, axis):
        """VI10 (F2d). Move the plane by the typed distance, clear the box."""
        if self._updating:
            return
        edit = self._deltaFields[axis]
        text = edit.text().strip()
        if not text:
            return
        scale, _suffix = self._unit()
        edit.clear()
        try:
            amount = from_display(text, scale)
        except ValueError:
            return
        if not amount:
            return
        plane = self._activePlane()
        point = plane.origin
        point[axis] += amount
        plane.origin = point
        self._gestureStep = None
        self._changed()

    def _retireHint(self):
        """The plane has been moved by hand: the hint has done its job."""
        if not self._hintRetired:
            self._hintRetired = True
            self._syncHint()

    def _syncHint(self):
        shown = (not self._hintRetired and any(
            plane.enabled and (plane.handle_visible or plane.surface_visible)
            for plane in self._planes))
        self._planeHint.setVisible(shown)

    def _planeToggled(self, index, checked):
        if self._updating:
            # The box is being set to what the state already says.
            return
        self._planes[index].enabled = bool(checked)
        if checked:
            # VI10 (F3a). Whether the handle shows is the plane's own
            # preference (the ◈ sets it), not something a tick re-asserts.
            self._selectPlane(index)
        self._syncFromState()
        self._emitChanged()

    def _selectPlane(self, index):
        self._active = index
        self._selectButtons[index].setChecked(True)
        self._gestureStep = None
        self._syncFromState()
        self.activePlaneChanged.emit(index)

    def _activePlane(self) -> SectionPlaneState:
        return self._planes[self._active]

    def activePlane(self) -> SectionPlaneState:
        return self._activePlane()

    def _changed(self):
        self._syncFromState()
        self._emitChanged()

    def _setAxis(self, axis):
        normal = [0.0, 0.0, 0.0]
        normal[axis] = 1.0
        self._activePlane().normal = normal
        self._gestureStep = None
        self._changed()

    def setViewNormal(self, normal):
        try:
            self._activePlane().normal = [float(value) for value in normal]
        except ValueError:
            return
        self._gestureStep = None
        self._changed()

    def setKeeps(self, keeps):
        """Turn the planes whose chosen side is the other one.

        *keeps* is ``{plane index: +-1}`` as the plane stands now (+1 keeps
        the side it keeps, -1 the other): Keep larger / smaller. A plane
        already on its side is left alone.
        """
        turned = False
        for index, keep in keeps.items():
            if 0 <= index < len(self._planes) and keep < 0:
                self._planes[index].flip()
                turned = True
        if turned:
            self._gestureStep = None
            self._changed()

    def _flip(self):
        self._activePlane().flip()
        self._gestureStep = None
        self._changed()

    def _rotate(self):
        try:
            tilt = float(self._tiltField.text() or 0)
            turn = float(self._turnField.text() or 0)
            plane = self._activePlane()
            n = rotated_normal(plane.state.normal, tilt, turn)
        except ValueError:
            self._syncFromState()
            return
        plane.setUnitNormal(n)
        self._gestureStep = None
        self._changed()

    def _snapToCentre(self):
        if self._bounds is None:
            return
        self._activePlane().origin = list(_middle(self._bounds))
        self._changed()

    def _snapToOrigin(self):
        self._activePlane().origin = [0.0, 0.0, 0.0]
        self._changed()

    def _originEdited(self, axis):
        """A point on the plane typed (in the display unit)."""
        if self._updating:
            return
        scale, _suffix = self._unit()
        edit = self._originFields[axis]
        plane = self._activePlane()
        if edit.text() == to_display(plane.origin[axis], scale,
                                     self._noise()):
            return
        try:
            value = from_display(edit.text(), scale)
        except ValueError:
            self._syncFromState()
            return
        point = plane.origin
        point[axis] = value
        plane.origin = point
        self._gestureStep = None
        self._changed()

    def _normalEdited(self, axis):
        if self._updating:
            return
        plane = self._activePlane()
        if self._normalFields[axis].text() == self._normalText(
                plane.normal[axis]):
            return
        try:
            value = float(self._normalFields[axis].text())
        except ValueError:
            self._syncFromState()
            return
        normal = list(plane.normal)
        normal[axis] = value
        try:
            plane.normal = normal
        except ValueError:
            # A zero or unreadable normal is refused; the field goes back.
            self._syncFromState()
            return
        self._gestureStep = None
        self._changed()

    def _equationEdited(self):
        """Plan 42 SG12. ``a x + b y + c z + d`` typed; four numbers make the
        plane, the side where it is not negative stays. A zero normal or an
        unreadable number puts the fields back."""
        if self._updating:
            return
        scale, _suffix = self._unit()
        plane = self._activePlane()
        same = to_equation(plane.origin, plane.normalised())
        # DP-7250: a number left as shown stands for the plane's own value,
        # not for the six figures of it; with all four left, nothing moves.
        shown = self._equationTexts(same)
        typed = [edit.text() for edit in self._equationFields]
        if typed == shown:
            return
        try:
            numbers = [exact if text == was else float(text)
                       for text, was, exact in zip(typed[:3], shown, same)]
            numbers.append(same[3] if typed[3] == shown[3]
                           else from_display(typed[3], scale))
            point, normal = from_equation(*numbers)
        except ValueError:
            self._syncFromState()
            return
        wanted = to_equation(point, normal)
        if all(abs(x - y) < 1e-12 for x, y in zip(same, wanted)):
            self._syncFromState()
            return
        plane.normal = list(normal)
        plane.origin = list(point)
        self._gestureStep = None
        self._changed()

    def _offsetEdited(self):
        """The offset typed, in the unit beside it."""
        if self._updating:
            return
        scale, _suffix = self._unit()
        plane = self._activePlane()
        text = self._offsetEdit.text()
        if text == to_display(plane.distance, scale, self._noise()):
            return
        try:
            metres = from_display(text, scale)
        except ValueError:
            self._syncFromState()
            return
        plane.setDistance(metres)
        self._gestureStep = None
        self._changed()

    def _positionChanged(self, value):
        if self._updating or self._bounds is None:
            return
        plane = self._activePlane()
        span = self._span(plane.state.normal)
        centre = self._centreOffset(plane)
        plane.setDistance(centre + (value / SLIDER_STEPS - 0.5) * span)
        self._gestureStep = None
        if self._positionSlider.isSliderDown():
            self._syncFromState()
            self.positionPulled.emit()
        else:
            self._changed()

    # -- stepping ----------------------------------------------------------- #

    def _stepChoiceChanged(self, _index):
        self._gestureStep = None
        self._syncFromState()

    def _stepEdited(self):
        self._gestureStep = None
        self._syncFromState()

    def currentStep(self):
        """``(metres, source)`` for the next −/+ step, or ``(0.0, None)``.

        *source* is ``'typed'``, ``'cell'`` (median cell thickness along n),
        ``'kept'`` (the last cell-scale step, when the plane cuts no cells
        now) or ``'domain'`` (a hundredth of the model, labelled so).
        """
        plane = self._activePlane()
        key = (self._active, plane.state.normal, self.stepChoice(),
               self._stepEdit.text())
        if self._gestureStep is not None and self._gestureStep[0] == key:
            return self._gestureStep[1], self._gestureStep[2]
        step, source = self._findStep(plane)
        if step:
            self._gestureStep = (key, step, source)
        return step, source

    def _findStep(self, plane):
        scale, _suffix = self._unit()
        if self.stepChoice() == STEP_TYPED:
            try:
                step = from_display(self._stepEdit.text(), scale)
            except ValueError:
                return 0.0, None
            return (abs(step), 'typed') if step else (0.0, None)
        step = None
        if self._stepProvider is not None:
            try:
                step = self._stepProvider(plane)
            except Exception:
                step = None
        if step is not None and math.isfinite(step) and step > 0:
            self._lastStep = float(step)
            return float(step), 'cell'
        if self._lastStep:
            return self._lastStep, 'kept'
        fallback = domain_step(self._span(plane.state.normal))
        return (fallback, 'domain') if fallback else (0.0, None)

    def nudge(self, direction, fine=False) -> bool:
        """Move the active plane one step along n (*direction* ±1)."""
        plane = self._activePlane()
        if self._bounds is None or not plane.enabled:
            return False
        step, _source = self.currentStep()
        if not step:
            return False
        if fine:
            step *= FINE_FRACTION
        plane.move(math.copysign(step, direction))
        self._changed()
        return True

    # -- presentation ------------------------------------------------------ #

    @staticmethod
    def _normalText(value):
        return '{:.6g}'.format(clean(value, NORMAL_NOISE))

    def _equationTexts(self, equation):
        """The four numbers of the plane equation as the panel shows them."""
        a, b, c, d = equation
        return [self._normalText(value) for value in (a, b, c)] + [
            to_display(d, self._unit()[0], self._noise())]

    def _unit(self):
        """``(scale, suffix)`` every length on the panel is shown in."""
        if self._bounds is None:
            return 1.0, 'm'
        return display_unit(max(self._bounds.size()))

    def _noise(self):
        """Plan 45 V7. Metres below which a length on this model reads 0
        (arithmetic noise, not a place); 0 with no model."""
        if self._bounds is None:
            return 0.0
        return display_noise(max(self._bounds.size()))

    def _span(self, unitNormal):
        """Extent of the model measured along ``unitNormal``."""
        if self._bounds is None:
            return 0.0
        size = self._bounds.size()
        return sum(abs(unitNormal[axis]) * size[axis]
                   for axis in range(3)) or 1.0

    def _centreOffset(self, plane):
        """The offset that puts *plane* through the middle of the model."""
        if self._bounds is None:
            return 0.0
        centre = _middle(self._bounds)
        n = plane.state.normal
        reference = plane.reference
        return sum(n[axis] * (centre[axis] - reference[axis])
                   for axis in range(3))

    def _stepText(self, step, source):
        if not source:
            return ''
        scale, suffix = self._unit()
        amount = '{0} {1}'.format(
            to_display(step, scale, self._noise()), suffix)
        if source == 'cell':
            return self.tr('≈ {0} (cell scale)').format(amount)
        if source == 'kept':
            return self.tr('{0} (last cell scale)').format(amount)
        if source == 'domain':
            return self.tr('{0} (model ÷ 100: no cells cut)').format(amount)
        return amount

    def _syncPlaneActions(self):
        full = len(self._planes) >= MAX_PLANES
        self._addPlaneButton.setEnabled(not full)
        self._addPlaneButton.setToolTip(
            self.tr('A section holds at most {0} planes. Delete one to add '
                    'another.').format(MAX_PLANES) if full
            else self.tr('Add another plane (up to {0})').format(MAX_PLANES))
        alone = len(self._planes) <= 1
        self._deletePlaneButton.setEnabled(not alone)
        self._deletePlaneButton.setToolTip(
            self.tr('A section keeps at least one plane.') if alone
            else self.tr('Delete {0}').format(self.planeName(self._active)))
        if not self._nameEdit.hasFocus():
            self._nameEdit.setText(self.planeName(self._active))

    def _syncFromState(self):
        wasUpdating = self._updating
        self._updating = True
        try:
            if self._solo is not None and (
                    self._solo >= len(self._planes)
                    or not self._planes[self._solo].enabled
                    or len(self.enabledPlanes()) < 2):
                self._solo = None
            scale, suffix = self._unit()
            plane = self._activePlane()
            noise = self._noise()
            for axis in range(3):
                self._originFields[axis].setText(
                    to_display(plane.origin[axis], scale, noise))
                self._originFields[axis].setCursorPosition(0)
                self._normalFields[axis].setText(
                    self._normalText(plane.normal[axis]))
                self._normalFields[axis].setCursorPosition(0)
            for edit, text in zip(self._equationFields, self._equationTexts(
                    to_equation(plane.origin, plane.normalised()))):
                edit.setText(text)
                edit.setCursorPosition(0)
            self._pointUnit.setText(suffix)
            self._deltaUnit.setText(suffix)
            reference = ', '.join(to_display(value, scale, noise)
                                  for value in plane.reference)
            self._referenceLabel.setText(
                self.tr('Offset measured from ({0}) {1}').format(
                    reference, suffix))
            count = len(self._planes)
            for index, widgets in enumerate(self._rowWidgets):
                for item in widgets:
                    item.setVisible(index < count)
                self._planeRowHosts[index].setVisible(index < count)
                if index >= count:
                    self._soloButtons[index].setChecked(False)
                    self._enableBoxes[index].setChecked(False)
                    self._gizmoButtons[index].setChecked(False)
                    self._sheetButtons[index].setChecked(True)
            self._syncPlaneActions()
            for index, state in enumerate(self._planes):
                name = self.planeName(index)
                self._selectButtons[index].setText(name)
                self._enableBoxes[index].setToolTip(
                    self.tr('Use {0}').format(name))
                self._enableBoxes[index].setAccessibleName(
                    self.tr('Enable {0}').format(name))
                self._enableBoxes[index].setChecked(state.enabled)
                unitNormal = [clean(value, NORMAL_NOISE)
                              for value in state.normalised()]
                self._summaries[index].setText(
                    '{0} {1}  ⟂ {2:.2g}, {3:.2g}, {4:.2g}'.format(
                        ', '.join(aligned(clean(value, noise) * scale
                                          for value in state.origin)),
                        suffix, *unitNormal))
                # VI10 (F3a). The button shows the plane's own preference.
                self._gizmoButtons[index].setEnabled(state.enabled)
                self._gizmoButtons[index].setChecked(
                    state.enabled and state.handle_visible)
                self._gizmoButtons[index].setToolTip(
                    self.tr('Show the draggable handle for {0}').format(name)
                    if state.enabled
                    else self.tr('Turn {0} on first').format(name))
                several = len(self.enabledPlanes()) > 1
                self._soloButtons[index].setEnabled(state.enabled and several)
                self._soloButtons[index].setChecked(
                    state.enabled and self._solo == index)
                self._soloButtons[index].setToolTip(
                    self.tr('Show only the cut of {0}').format(name)
                    if state.enabled and several
                    else self.tr('Needs two planes on'))
                self._sheetButtons[index].setEnabled(state.enabled)
                self._sheetButtons[index].setChecked(state.surface_visible)
                self._sheetButtons[index].setToolTip(
                    self.tr('Show the sheet of {0}').format(name)
                    if state.enabled
                    else self.tr('Turn {0} on first').format(name))

            offset = plane.distance
            self._offsetEdit.setText(to_display(offset, scale, noise))
            self._offsetUnit.setText(suffix)
            self._offsetEdit.setToolTip(self.tr(
                'Signed distance of the plane from its reference point, '
                'along the normal, in {0}. Type a value to move it.').format(
                    suffix))
            span = self._span(plane.state.normal)
            if span and self._bounds is not None:
                position = ((offset - self._centreOffset(plane)) / span + 0.5)
                self._positionSlider.setValue(
                    int(round(min(max(position, 0.0), 1.0) * SLIDER_STEPS)))

            typed = self.stepChoice() == STEP_TYPED
            self._stepEdit.setEnabled(typed)
            steppable = plane.enabled and self._bounds is not None
            self._stepDown.setEnabled(steppable)
            self._stepUp.setEnabled(steppable)
            if self._stepHeld:
                pass        # the note follows when the drag is let go
            elif steppable:
                step, source = self.currentStep()
                self._stepNote.setText(self._stepText(step, source))
            else:
                self._stepNote.setText('')
            self._lookButton.setEnabled(plane.enabled)
            self._syncPieces()
            self._syncHint()
        finally:
            self._updating = wasUpdating
