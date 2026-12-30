"""Facade-only Geometry Repair workflow page."""
from __future__ import annotations

import json
from typing import NamedTuple

import qasync
import shiboken6

from PySide6.QtCore import (
    QCoreApplication, QEvent, QObject, QSignalBlocker, Qt, QTimer, Signal)
from PySide6.QtGui import QPainter
from PySide6.QtWidgets import QButtonGroup

from foammesh.core import display_unit
from foammesh.core.geometry.diagnostics.repair import (
    REPAIR_BANDS, TESSELLATED_ACTIONS,
)
from foammesh.core.mesh.presentation import count_text
from foammesh.core.naming import humanise_option
from PySide6.QtWidgets import (
    QScrollArea,
    QAbstractItemView, QCheckBox, QComboBox, QDialog, QDialogButtonBox,
    QFormLayout, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMessageBox,
    QPushButton, QRadioButton, QSizePolicy, QStackedWidget, QTabWidget, QTableWidget, QTableWidgetItem,
    QApplication, QTextEdit, QToolButton, QTreeWidget, QTreeWidgetItem,
    QVBoxLayout, QWidget)

from widgets.fit_to_text import FlowLayout, fit_to_text

from foammesh.app import app
from foammesh.support.weak_slot import weak_slot
from foammesh.view.outside_task import modal
from foammesh.core.facade.errors import FacadeError, was_cancelled
from foammesh.view import closed_case
from foammesh.view.case_change import AsBuilt
from foammesh.view.facade_client import FailedResult, query, submit
from foammesh.view.geometry.boundary_panel import BoundaryPanel
from foammesh.view.geometry.feature_angle_panel import FeatureAnglePanel
from foammesh.view.step_page import StepPage, open_session
from foammesh.view.theming.metrics import (
    FORM_MARGIN, MARGIN_NONE, CompactDoubleSpinBox, CompactSpinBox,
    align_unit_column, autofit_table, unit_cell)
from foammesh.view.theming.sheet_form import (LabelWidthWatcher, SheetForm,
                                               elide_combos,
                                               share_label_width)
from foammesh.view.widgets.folded_note import FoldedNote
from foammesh.view.widgets.folder_header import FolderHeader
from foammesh.view.workflow_controls.lock_chip import (
    CONFIRM, LOCKED, LockChip, ReadOnlyGuard, unlock_ask_text)
from foammesh.view.widgets.segmented_control import SegmentedControl
from foammesh.view.widgets.table_filling import filling
from foammesh.view.workflow_controls.field_widgets import LengthDoubleSpinBox
from foammesh.view.workflow_controls.length_box import (
    LengthPointsEdit, ModelLengthBox, length_cell)
from foammesh.view.widgets.justification_dialog import JustificationDialog
from widgets import async_message_box as messages
from widgets.async_dialog import openDialog
from widgets.progress_dialog import ProgressDialog

#: Findings columns holding a number rather than a name (Count, Size).
_NUMERIC_FINDING_COLUMNS = (2, 3)

#: DP-515. Repair parameters that tune how a solid is re-triangulated rather
#: than what is repaired. They are kept, editable and sent, but under the
#: plan's `Advanced` fold instead of inside the card of the action that
#: carries them (MA-08).
_SPECIALIST_PARAMETERS = frozenset({'linear_deflection',
                                    'angular_deflection_deg'})

#: Readiness states the product only accepts against a written reason.
_JUSTIFIED_STATES = frozenset({'blocked', 'wrap_recommended'})

#: What each repair action does, said in words a reader who has never read
#: the repair catalogue can act on. DP-207: sentence case, not title case.
#: `humanise_option` cannot do this -- it spells `tess.fill_holes` as
#: `Tess.fill holes`, which names the module rather than the work.
_ACTION_NAMES = {
    'tess.weld': 'Weld coincident points',
    'tess.dedupe': 'Remove duplicate triangles',
    'tess.orient': 'Point every triangle the same way',
    'tess.drop_fragments': 'Drop stray shell fragments',
    'tess.fill_holes': 'Fill holes in the surface',
    'tess.fix_nonmanifold': 'Remove loose fins',
    'tess.collapse_slivers': 'Collapse needle-thin triangles',
    'tess.detect_intersections': 'Find triangles that pass through each other',
    'cad.analyze': 'Check the solid for defects',
    'cad.fix_shape': 'Repair the solid',
    'cad.sew': 'Sew faces into a closed shell',
    'cad.fix_wireframe': 'Repair edges and vertices',
    'cad.remove_small_faces': 'Remove faces too small to mesh',
    'cad.unify_same_domain': 'Merge faces that lie in one surface',
    'cad.orient_and_solidify': 'Close the shell into a solid',
    'cad.retessellate': 'Rebuild the triangles from the solid',
    'cad.rediagnose': 'Check the solid again',
}


def _actionName(action: str) -> str:
    """The words a repair action is offered under (DP-218)."""
    named = _ACTION_NAMES.get(str(action))
    if named:
        return named
    return humanise_option(str(action).split('.')[-1])


def repair_effect_text(preview: dict) -> tuple[bool, str]:
    """Whether a previewed repair would write anything, and what it did.

    DP-487. Audit 0923 MA-03, case S1: **Weld coincident points** merged 0
    points and touched nothing, the preview said only `1 repair action
    previewed`, and the confirm asked to create a new revision -- which was
    then presented as a repair. The preview has always recorded each action's
    ``status``; this says it, and keeps apart the one thing a revision can do
    when every action did nothing: re-write the file from the surface as it
    was read, which is not the action's work and is named separately.

    Returns ``(writes, text)``. ``writes`` is False when nothing would change,
    in which case the store refuses to write a revision at all.
    """
    effect = preview.get('effect') or {}
    applied = [_actionName(item) for item in effect.get('applied') or ()]
    idle = [_actionName(item) for item in effect.get('no_effect') or ()]
    normalization = effect.get('normalization') or {}
    sentences = []
    if applied:
        sentences.append('Changes the surface: {0}.'.format(', '.join(applied)))
    if idle:
        sentences.append('Had no effect: {0}.'.format(', '.join(idle)))
    dropped = int(normalization.get('dropped_facets') or 0)
    if not applied and dropped:
        sentences.append(
            'No selected repair changed the surface. The new revision would '
            'only be a re-written copy of the surface as it was read, without '
            'the {0} the reader already discarded.'.format(
                count_text(dropped, 'zero-area facet')))
    elif dropped:
        sentences.append(
            'The new revision also leaves out the {0} the reader already '
            'discarded.'.format(count_text(dropped, 'zero-area facet')))
    # DP-8887. How much of the surface goes with the fins.
    fins = sum(int((item.get('detail') or {}).get('fins_removed') or 0)
               for item in preview.get('entries') or ()
               if isinstance(item.get('detail'), dict))
    if fins:
        sentences.append('{0} of loose fins {1} removed.'.format(
            count_text(fins, 'triangle'), 'is' if fins == 1 else 'are'))
    sentences.extend(_droppedPieces(preview))
    # DP-8060. Which small faces go, or that none is small enough.
    small = (preview.get('small_faces') or {}).get('text')
    if small:
        sentences.append(display_unit.in_text(small))
    outcome = effect.get('outcome')
    if outcome == 'stopped':                                    # DP-9346
        return False, ('The repair took too long and was stopped before it '
                       'finished. No new revision is written. Close other '
                       'programs and try again, or choose fewer repairs.')
    sentences.extend(_newFaults(preview))                       # DP-9396
    if 'tess.collapse_slivers' in (effect.get('no_effect') or ()):
        # DP-9385. Said why, and that it is not a stop.
        sentences.append('The needle triangles stay: none of their short '
                         'sides can be removed without changing the shape. '
                         'They do not stop meshing.')
    if outcome == 'none':
        sentences.append('The surface is unchanged, so no new revision is '
                         'written.')
    return outcome != 'none', ' '.join(sentences)


#: How many of the pieces a repair takes away are named one by one.
_PIECES_NAMED = 5


def _droppedPieces(preview: dict) -> list:
    """DP-9466. Which loose pieces the repair takes away, and how large."""
    pieces = [piece for item in preview.get('entries') or ()
              if isinstance(item.get('detail'), dict)
              for piece in item['detail'].get('regions_dropped') or ()]
    if not pieces:
        return []
    pieces.sort(key=lambda piece: -float(piece.get('size') or 0))
    said = ['{0} of {1}, {2} across'.format(
        count_text(int(piece['cells']), 'triangle'),
        ' and '.join(piece.get('surfaces') or ['the surface']),
        display_unit.short_length(float(piece.get('size') or 0)))
        for piece in pieces[:_PIECES_NAMED]]
    if len(pieces) > _PIECES_NAMED:
        said.append('{0} more'.format(len(pieces) - _PIECES_NAMED))
    return ['Takes away {0}: {1}.'.format(
        count_text(len(pieces), 'loose piece'), '; '.join(said))]


#: DP-9396. Faults a repair can make while it mends others.
_REPAIR_FAULTS = ('open_edges', 'non_manifold_edges', 'duplicate_triangles',
                  'degenerate_triangles', 'needle_triangles',
                  'self_intersections')


def _newFaults(preview: dict) -> list:
    """What the previewed surface has more of than it had, and whether it is
    still open, in the words of the findings."""
    def found(key):
        return {item.get('kind'): item for item in
                ((preview.get(key) or {}).get('findings') or ())}

    before, after = found('diagnostics_before'), found('diagnostics_after')
    more = [str(item.get('message') or '').rstrip('.')
            for kind, item in after.items()
            if kind in _REPAIR_FAULTS and item.get('message')
            and int(item.get('count') or 0)
            > int((before.get(kind) or {}).get('count') or 0)]
    if not more:
        return []
    return ['It also makes new faults: {0}.'.format('; '.join(more))]


def _errorDetail(error) -> str:
    """The sentence a refused facade call carries, or the exception itself."""
    details = getattr(error, 'details', None) or {}
    return display_unit.in_text(details.get('error') or error)


def _isStale(error) -> bool:
    """DP-8102. Whether *error* says that the geometry is a newer one."""
    return 'preview_stale' in (
        str(error), str((getattr(error, 'details', None) or {}).get('error')))


def wrapRefusalText(error) -> str:
    """DP-7093. What a refused wrap says, in words and with its numbers.

    The facade's refusal carries the wrap's own code (``deviation_exceeded``,
    ``leak_detected``, ``preview_stale``) and its measurements; a code is not
    an answer to a person who pressed Build coarse preview.
    """
    details = getattr(error, 'details', None) or {}
    code = str(details.get('error') or '')
    if code == 'deviation_exceeded':
        try:
            return (
                'The wrap cannot stay within the requested deviation: it '
                'moves the surface by up to {0}, and {1} is permitted. '
                'Allow a larger maximum deviation, or wrap on a finer grid '
                '(a larger base resolution or a smaller smallest feature).'
            ).format(_sizeText(float(details['measured']), 'm'),
                     _sizeText(float(details['permitted']), 'm'))
        except (KeyError, TypeError, ValueError):
            return ('The wrap cannot stay within the requested deviation. '
                    'Allow a larger maximum deviation, or wrap on a finer '
                    'grid.')
    if code == 'leak_detected':
        return ('The wrap is not watertight: the geometry leaks at the gaps '
                'it could not close. Allow a larger maximum gap, or wrap on '
                'a finer grid.')
    if code == 'preview_stale':
        return ('The geometry changed since the preview was built. Build '
                'the coarse preview again.')
    return _errorDetail(error)


def _findingsFirst(records: dict) -> dict:
    """DP-9156. *records* with what was found and what will be done ahead
    of the versions, fingerprints and ids."""
    found = [{'name': humanise_option(finding.get('kind')),
              'geometry': item.get('name'),
              'count': finding.get('count'),
              'said': display_unit.in_text(finding.get('message') or '')}
             for item in (records.get('readiness') or {}).get('geometries', ())
             for finding in (item.get('diagnostics') or {}).get('findings', ())
             if finding.get('count')]
    ordered = {'findings': found}
    if 'plan' in records:
        ordered['plan'] = records['plan']
    ordered.update((key, value) for key, value in records.items()
                   if key != 'plan')
    return ordered


def wrapVolumeText(volume) -> str:
    """DP-9580. The volume of a closed surface before and after its wrap, or
    '' for a surface that holds none."""
    if not volume:
        return ''
    from foammesh.core import display_unit
    before, after = float(volume['before']), float(volume['after'])
    return QCoreApplication.translate(
        'GeometryRepairPage',
        'Volume: {0} before the wrap, {1} after it ({2:+.1%})').format(
            display_unit.format_volume(before),
            display_unit.format_volume(after), after / before - 1)


def _sizeText(size, unit) -> str:
    """A finding's characteristic size; a length in the project display unit.

    Plan 40 UXB3 (#36): metres are shown in the display unit with four
    significant figures, other units (cells, ...) keep their own word.
    """
    from foammesh.core import display_unit
    if (unit or '') == 'm':
        return display_unit.format_length(size)
    return ' '.join(part for part in (f'{size:.6g}', unit or '') if part)


class _ElidedLabel(QLabel):
    """A one-line label that elides in the middle and keeps the whole text in
    its tool tip (UXB9, #36): a long revision name is cut where it is
    clearly cut, not where the column happens to end."""

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setPen(self.palette().windowText().color())
            painter.drawText(
                self.rect(), int(Qt.AlignmentFlag.AlignVCenter
                                 | Qt.AlignmentFlag.AlignLeft),
                self.fontMetrics().elidedText(
                    self.text(), Qt.TextElideMode.ElideMiddle, self.width()))

    def minimumSizeHint(self):
        size = super().minimumSizeHint()
        size.setWidth(self.fontMetrics().horizontalAdvance('Current: …'))
        return size


class _CurrentPageStack(QStackedWidget):
    """A stack that asks for the room of the page it shows.

    ``QStackedWidget`` asks for the tallest page it holds, shown or not, so
    the Wrap options (a taller page) raised the minimum of the whole
    Preparation step while Repair was on screen: the step overflowed the
    508 px column of a 700 px window by 24 px with nothing to scroll to
    reach. The page that is showing sets the floor; the others set it when
    they are chosen, and the column scrolls that once.
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self.currentChanged.connect(lambda _index: self.updateGeometry())

    def _current(self):
        return self.currentWidget()

    def minimumSizeHint(self):
        page = self._current()
        if page is None:
            return super().minimumSizeHint()
        return page.minimumSizeHint()

    def sizeHint(self):
        page = self._current()
        if page is None:
            return super().sizeHint()
        return page.sizeHint()


class _ChoicePage(QWidget):
    """One choice of the stack above; it asks for no height while hidden.

    DP-7942. The settings column asks the step for its height at the column's
    width (DP-7079). Qt puts that question to every page of a stack, shown or
    not, and past the stack itself: the hidden Wrap options answered 540 px
    with Repair on screen, which needs 108, and the step scrolled.
    """

    def heightForWidth(self, width):                        # noqa: N802
        return 0 if self.isHidden() else super().heightForWidth(width)

    def minimumSizeHint(self):                              # noqa: N802
        size = super().minimumSizeHint()
        if self.isHidden():
            size.setHeight(0)
        return size


class PreparationChoices(QWidget):
    """Repair, Wrap and Use as-is as one radio group over a stack (UXB9, #35).

    They are three alternatives for one step, not three documents, so they
    are a group of radio buttons rather than tabs. The stack keeps the
    ``widget(i)`` / ``currentIndex()`` / ``setCurrentIndex()`` / ``count()``
    reading the page and its tests already use.
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName('geometryPreparationActions')
        column = QVBoxLayout(self)
        column.setContentsMargins(0, 0, 0, 0)
        # Plan 44 MF14. Three alternatives for one step are one segmented
        # row, not three radio buttons with indicator circles. The radios
        # stay as hidden aliases (Q8): same objects, same object names, same
        # `toggled` signal, so nothing that addressed them notices.
        self._segments = SegmentedControl(self)
        self._segments.setObjectName('geometryPreparationSegments')
        self._segments.setAccessibleName('Preparation method')
        self._group = QButtonGroup(self)
        self._group.setExclusive(True)
        self._buttons = []
        self._stack = _CurrentPageStack(self)
        column.addWidget(self._segments)
        column.addWidget(self._stack, 1)

    def addChoice(self, page, text):
        index = self._stack.addWidget(page)
        button = QRadioButton(text, self)
        button.setObjectName('preparationChoice{0}'.format(index))
        self._group.addButton(button, index)
        button.toggled.connect(
            lambda checked, i=index: checked and self._stack.setCurrentIndex(i))
        self._buttons.append(button)
        self._segments.addOption(text, key=index, alias=button)
        if index == 0:
            button.setChecked(True)
        return index

    def widget(self, index):
        return self._stack.widget(index)

    def count(self):
        return self._stack.count()

    def currentIndex(self):
        return self._stack.currentIndex()

    def setCurrentIndex(self, index):
        if 0 <= index < len(self._buttons):
            self._buttons[index].setChecked(True)

    def choiceText(self, index):
        return self._buttons[index].text()

    def choiceButtons(self):
        return list(self._buttons)


class PreparationVerdict(NamedTuple):
    """What Proceed on Preparation may do, and what to say about it.

    Plan 32 section 2: repair is optional. Three answers, and the page is
    the only thing that can give them, because it is the thing holding the
    readiness report and the recorded decision.

    ``can_proceed``   a prepared revision is already current; go.
    ``accept_as_is``  nothing here needs a written reason, so the press the
                      user already made is enough to record and freeze one.
    neither           refuse, and ``message`` says what must be fixed.

    ``stale`` is a decision recorded against a geometry that has changed
    since. It is not a decision about this geometry, so it is treated as
    none at all -- and said out loud, because the reader can see that
    something was recorded.
    """

    can_proceed: bool
    accept_as_is: bool
    stale: bool
    state: str
    message: str


class _WholeText(QObject):
    """DP-7946. Holds a wrapped label at the height of its lines: the page's
    scroll area gave it less, and its first and last lines were cut."""

    def __init__(self, label):
        super().__init__(label)
        label.installEventFilter(self)

    def eventFilter(self, label, event):  # noqa: N802 (Qt name)
        if event.type() in (QEvent.Type.Resize, QEvent.Type.FontChange):
            label.setMinimumHeight(label.heightForWidth(label.width()))
        return False


class GeometryRepairPage(StepPage):
    #: DP-301. Emitted by the control on a choice that finishes preparation.
    #: The shell owns the route out of a step -- settling the task this page
    #: hosts, and opening whichever row the engine says comes next -- so the
    #: page asks for that route rather than growing a second copy of it.
    proceedRequested = Signal()
    #: DP-7867. What `hasUnsavedEdits` answers may have changed.
    editsChanged = Signal()
    #: DP-8102. The press that asked to go on wrote a repair first.
    _justRepaired = False
    #: DP-8257. Whether the case shown has yet to say how it was prepared.
    _wayUnread = True

    def __init__(self, ui):
        widget = QWidget(ui.content)
        widget.setObjectName('geometryRepairPage')
        ui.content.insertWidget(1, widget)
        ui.geometryRepairPage = widget
        super().__init__(ui, widget)
        self._report = None
        self._readinessAsked = 0
        #: DP-9049. The revisions the refusal on screen was said of.
        self._refusedOf = None
        self._readinessOwed = False
        self._readinessCase = None
        self._followsMesher = False
        self._lastSync = (False, False)
        self._repairPlan = None
        #: DP-300. What the page used to print into the column as indented
        #: JSON -- the readiness report, the plan the mesher receives, the
        #: last preview. Kept, and shown when the reader asks for it.
        self._details = {}

        layout = QVBoxLayout(widget)
        # DP-6736. A locked Preparation greyed the whole page (`setEnabled`
        # on its widget) and nothing on it unlocked it. The page now stays
        # readable and read-only, with the lock chip a task page has at its
        # head: a first press asks, naming what goes, a second unlocks.
        self._lockChip = LockChip(widget, chip_name='preparationUnlock',
                                  ask_provider=self._unlockAsk)
        self._lockChip.setObjectName('preparationLock')
        self._lockChip.setDescription(LOCKED, self.tr(
            'Locked: this step is finished, so the prepared geometry stays '
            'as it was meshed. Unlocking discards the prepared geometry and '
            'everything meshed from it; later steps keep their values but '
            'go back to not done.'))
        self._lockChip.chip.setAccessibleName(self.tr('Unlock to edit'))
        self._lockChip.unlockConfirmed.connect(self._unlockFromChip)
        self._lockChip.setVisible(False)
        layout.addWidget(self._lockChip)
        self._readOnly = ReadOnlyGuard(
            widget, exempt=self._staysLiveWhenLocked,
            focus_target=lambda: self._lockChip.chip,
            reason=self._lockReason)
        # Plan 32 section 4.1. The outline row is `3. Preparation` and the
        # page says the same word at its head. It is everything that has to
        # be true of the geometry before the chosen method can mesh it --
        # repair, wrap, a recorded decision to use it as it stands, and for
        # Gmsh the import and healing settings that used to be a task row of
        # their own.
        title = QLabel(self.tr('Preparation'), widget)
        title.setObjectName('preparationTitle')
        font = title.font()
        font.setBold(True)
        title.setFont(font)
        # Plan 44 MF5. The settings sheet's one header says `3. Preparation`
        # above this page; the label stays built (the accessible name of the
        # page, and what the words are authored in) and out of the layout.
        title.setVisible(False)
        # Plan 42 SG5. The one Feature-angle control, before the fork: every
        # place that holds an angle reads or derives it from this.
        self._featureAnglePanel = FeatureAnglePanel(parent=widget)
        layout.addWidget(self._featureAnglePanel)

        # Plan 43 LY13 (D2, DP-1473). The boundary tools: patch table, inline
        # rename, viewport highlight, Merge, Split merged, Feature angle and
        # Split by angle (B-062..068). `geometry.patches.*` needs no repair,
        # so they are offered before the fork and serve both engines. Folded
        # by default so the three choices below keep their height.
        # Plan 44 MF14. One disclosure idiom: a card title with a chevron
        # (`FolderHeader`). `surfaceNamesToggle` stays as the hidden,
        # checkable alias that carries the state, so the id the tests and the
        # tool register know is unchanged.
        self._surfaceNamesHeader = FolderHeader(self.tr('Surface names'), widget)
        self._surfaceNamesHeader.setObjectName('surfaceNamesHeader')
        self._surfaceNamesHeader.setChecked(False)
        self._surfaceNamesHeader.setAccessibleDescription(self.tr(
            'Name, merge and split the boundaries the solver will see.'))
        layout.addWidget(self._surfaceNamesHeader)
        # DP-7892. The names the mesh cannot carry as they are typed. The
        # note was made for a task that has no page of its own, so nobody saw
        # it. The open card says it under its list.
        self._writtenNames = QLabel(widget)
        self._writtenNames.setObjectName('surfaceNamesNote')
        self._writtenNames.setWordWrap(True)
        self._writtenNames.setVisible(False)
        layout.addWidget(self._writtenNames)
        self._surfaceNamesToggle = QToolButton(widget)
        self._surfaceNamesToggle.setObjectName('surfaceNamesToggle')
        self._surfaceNamesToggle.setText(self.tr('Surface names'))
        self._surfaceNamesToggle.setCheckable(True)
        self._surfaceNamesToggle.setAccessibleDescription(self.tr(
            'Name, merge and split the boundaries the solver will see.'))
        self._surfaceNamesToggle.setVisible(False)
        self._surfaceNamesHeader.toggled.connect(
            self._surfaceNamesToggle.setChecked)
        self._boundaryPanel = BoundaryPanel(widget)
        self._boundaryPanel.setVisible(False)
        self._boundaryPanel.geometryChanged.connect(self.refresh)
        self._surfaceNamesToggle.toggled.connect(self._toggleSurfaceNames)
        layout.addWidget(self._boundaryPanel)

        # DP-78. Every button on this page used to act on `geometries[0]`,
        # while the banner above aggregated the readiness of all of them. On
        # a part-plus-farfield import that is how the page came to advertise
        # `Repairable` and then suggest nothing: the readiness belonged to the
        # part and the question was put to the farfield. The buttons now act
        # on whichever geometry this names, and it opens on the one in the
        # worst state, because that is the one the banner is talking about.
        # DP-80. True only once the user has picked from the list themselves.
        self._geometryPinned = False
        # DP-300. The row is a control, not a report, so it may stand above
        # the choices -- but only when there is a choice to make. On the one
        # geometry a case usually holds it would be a line that never
        # changes, so the whole row goes, label and all, rather than the
        # label staying behind to head an empty space.
        self._chooserRow = QWidget(widget)
        self._chooserRow.setObjectName('repairGeometryChooser')
        chooser = QHBoxLayout(self._chooserRow)
        chooser.setContentsMargins(0, 0, 0, 0)
        self._geometryLabel = QLabel(self.tr('Prepare geometry:'),
                                     self._chooserRow)
        self._geometrySelect = QComboBox(self._chooserRow)
        self._geometrySelect.setObjectName('repairGeometrySelect')
        # DP-534. Sized to its longest geometry name, this combo held the
        # page wider than the settings column on a long-named case. It
        # now asks for twelve characters and elides past them.
        self._geometrySelect.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self._geometrySelect.setMinimumContentsLength(12)
        # Plan 44 F4. Twelve characters and the label asked 265 px of the
        # 259 px a 1280 px window's sheet gives the page; the combo elides
        # (MF14), its whole name in its tooltip.
        elide_combos(self._geometrySelect)
        self._geometrySelect.currentIndexChanged.connect(self._geometryChosen)
        chooser.addWidget(self._geometryLabel)
        chooser.addWidget(self._geometrySelect, 1)
        self._chooserRow.setVisible(False)
        layout.addWidget(self._chooserRow)

        # DP-300. The three choices are what this step is for, and they open
        # it. What used to stand above them -- a sentence restating the
        # readiness verdict and a six-column table holding a five-row floor
        # whether or not it had five rows -- pushed them 189 px down a column
        # the shell had already had to make scroll. The verdict and the
        # findings are what the Repair choice is decided from, so they are
        # inside it.
        tabs = PreparationChoices(widget)
        self._choices = tabs
        tabs.addChoice(self._buildRepairTab(tabs), self.tr('Repair'))
        tabs.addChoice(self._buildWrapTab(tabs), self.tr('Wrap'))
        # R178. The Boundaries tab that used to sit here is on 1. Geometry
        # now. Naming a boundary is not a repair: `geometry.patches.*` reads
        # the artifact store directly and needs no repair, no wrap and no
        # prepared revision, and the boundaries are already rows in the
        # geometry tree (R169). A user whose geometry was clean never opened
        # this page and so never found the controls that name the inlet.
        tabs.addChoice(self._buildUseTab(tabs), self.tr('Use as-is'))
        layout.addWidget(tabs, 1)
        # Plan 44 MF14. Every form on the page (the wrap options, the repair
        # plan's parameters) shares one label column, 44 % of the page at
        # most; it is measured again whenever the plan is rebuilt or the
        # page is resized.
        self._labelWatcher = LabelWidthWatcher(
            widget, lambda: widget.findChildren(SheetForm))
        self._labelWatcher.run()
        # DP-514. `Cancel running preparation` stood in the Repair tab's
        # button row at all times, beside the three presses that start
        # something, and did nothing unless one of them was still running
        # -- the facade answers `idle` when there is no job to stop. It is
        # the page's now, because a wrap is as cancellable as a repair, and
        # it is shown only while this page is waiting on a preparation job.
        self._preparationJobs = 0
        self._cancelButton = QPushButton(
            self.tr('Cancel running preparation'), widget)
        self._cancelButton.setObjectName('cancelPreparation')
        self._cancelButton.setAccessibleDescription(
            self.tr('Stop a repair or wrap that is still running.'))
        self._cancelButton.clicked.connect(self._cancelPreparation)
        fit_to_text(self._cancelButton)
        self._cancelButton.setVisible(False)
        layout.addWidget(self._cancelButton, 0, Qt.AlignmentFlag.AlignLeft)

        # Plan 54 W2 (Q8). The Gmsh import and healing values are asked
        # here again, on a Gmsh case only: the mesher is known before this
        # step now, and the Gmsh row they had moved to (Plan 42 SG11) is
        # merged away. On Gmsh this step asks whether the CAD is fit to mesh
        # (heal, fuse contacts); snappyHexMesh has no import stage and shows
        # no such section.
        #
        # The panel is built on the first showing rather than here: it is
        # sixteen editors, and a case meshed with snappyHexMesh never needs
        # them.
        self._engineId = ''
        self._healingPanel = None
        self._healingBody = QWidget(widget)
        self._healingBody.setObjectName('gmshHealingBody')
        self._healingLayout = QVBoxLayout(self._healingBody)
        self._healingLayout.setContentsMargins(0, 0, 0, 0)
        self._healingHeader = FolderHeader(
            self.tr('Import and healing'), widget)
        self._healingHeader.setObjectName('gmshHealingHeader')
        self._healingHeader.setAccessibleName(
            self.tr('Import and healing settings for Gmsh'))
        self._healingHeader.setToolTip(self.tr(
            'How Gmsh reads the geometry when it meshes it: the tolerances, '
            'the sewing, the fixes its CAD importer applies, and how '
            'touching solids are fused'))
        self._healingHeader.setChecked(False)
        layout.addWidget(self._healingHeader)
        layout.addWidget(self._healingBody)
        self._healingHeader.setContents(self._healingBody)
        self._healingHeader.setVisible(False)
        self._healingBody.setVisible(False)

        # DP-534 (audit 0924, S5/S6). The strip, the combo and the button
        # share one row, and each used to be at least as wide as its own
        # text -- the strip pinned by `fit_to_text`, the combo sized to its
        # longest revision name -- so the row's floor grew with the
        # geometry's name. With `two_cubes_one_file` it passed the settings
        # column: this page was clipped on the right, and because the page
        # stack was as wide as its widest page, every snappy stage page was
        # pushed wider than the column too and scrolled its heading off the
        # left edge. Now the strip and the combo share what the button
        # leaves: the strip stops asking for its text's width (a name with
        # no spaces could not wrap anyway) and keeps the whole text in its
        # tool tip, and the combo elides past ten characters.
        revisions = QHBoxLayout()
        self._revisionStrip = _ElidedLabel(widget)
        self._revisionStrip.setObjectName('geometryRevisionStrip')
        strip_policy = self._revisionStrip.sizePolicy()
        strip_policy.setHorizontalPolicy(QSizePolicy.Policy.Ignored)
        self._revisionStrip.setSizePolicy(strip_policy)
        self._revisionSelect = QComboBox(widget)
        self._revisionSelect.currentIndexChanged.connect(self._inspectRevision)
        self._revisionSelect.currentTextChanged.connect(
            self._revisionSelect.setToolTip)
        # Plan 44 F4. The combo (ten characters) and "Restore selected
        # revision" asked 327 px in the 259 px of a 1280 px window's sheet,
        # and the button was cut. The button says "Restore revision" and
        # keeps the whole sentence as its description and tooltip; the combo
        # elides (MF14), its whole text in its tooltip.
        self._revisionRestore = QPushButton(self.tr('Restore revision'), widget)
        self._revisionRestore.setAccessibleDescription(self.tr(
            'Restore the revision selected beside this button.'))
        self._revisionRestore.setToolTip(
            self._revisionRestore.accessibleDescription())
        self._revisionRestore.clicked.connect(self._restoreRevision)
        self._revisionSelect.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self._revisionSelect.setMinimumContentsLength(10)
        elide_combos(self._revisionSelect)
        # DP-9368. Which revision is current has a line of its own.
        layout.addWidget(self._revisionStrip)
        revisions.addWidget(self._revisionSelect, 1)
        revisions.addWidget(self._revisionRestore)
        layout.addLayout(revisions)

    @staticmethod
    def _rowsHigh(view, rows: int) -> int:
        """The height a table needs for ``rows`` rows and its header."""
        line = view.fontMetrics().height() + 12
        header = view.horizontalHeader().sizeHint().height() or line
        return rows * line + header + 2 * view.frameWidth()

    #: Readiness states, least to most serious. Both the banner and the
    #: geometry chooser rank by this, so they agree about which geometry the
    #: page is talking about (DP-78).
    _STATE_ORDER = ('ready', 'repairable', 'wrap_recommended', 'blocked')

    #: Findings column that absorbs the slack: the finding name, which is
    #: elided in the middle before any count, size or severity is cut.
    _FINDINGS_SLACK_COLUMN = 1
    #: DP-515. The raw repair-action ids (`cad.sew, cad.fix_shape`). The
    #: plan below names the same actions in words, with a checkbox each; the
    #: ids stay on the row and in `Details…`.
    _FINDINGS_ACTION_COLUMN = 5

    def _releaseFindingsFloor(self, *_args):
        # Model signals can outlive the table during teardown.
        findings = getattr(self, '_findings', None)
        if findings is None or not shiboken6.isValid(findings):
            return
        findings.setMinimumHeight(0)

    def _fitFindingColumns(self):
        """Give the finding name the width its own text needs (R6/R77).

        ``fit_headers`` hands *every* column the widest header's width as a
        floor, so `Count`, `Size` and `Severity` -- three nearly empty columns
        -- each reserved as much room as `Repair actions` and starved the
        column that carries the meaning: row one rendered as `Self ...` (which
        could be self-intersection or self-proximity) and the panel still
        needed a horizontal scrollbar. Sizing each column to its own contents
        instead makes the name whole and the scrollbar unnecessary.
        """
        header = self._findings.horizontalHeader()
        for column in range(self._findings.columnCount()):
            header.setSectionResizeMode(
                column,
                QHeaderView.ResizeMode.Stretch
                if column == self._FINDINGS_SLACK_COLUMN
                else QHeaderView.ResizeMode.ResizeToContents)
        # Only the slack column can be squeezed to this floor; the others are
        # sized to their own header and contents, so no title clips. The
        # floor is a short word, not `Severity`: the floor applies to every
        # column, and a `Severity`-wide floor held `Count` at twice its
        # width and pushed Severity past the panel edge (DP-515).
        header.setMinimumSectionSize(
            header.fontMetrics().horizontalAdvance(self.tr('Count')) + 16)
        # DP-515, MA-08. MEASURED on G3 (`step_unsewn_gap.step`, 1920 x
        # 1024): six content-sized columns wider than the panel, so the
        # table scrolled sideways and the panel edge cut `Warning` and
        # `Not evaluated` in Severity. The action ids are hidden (the plan
        # names them) and the geometry column only shows when there is more
        # than one geometry to tell apart (`_renderReadiness`); what is
        # left fits, and the finding name takes whatever width remains.
        self._findings.setColumnHidden(self._FINDINGS_ACTION_COLUMN, True)
        self._findings.setTextElideMode(Qt.TextElideMode.ElideMiddle)

    def _planEmptyText(self, *, suggested: bool) -> str:
        """What the empty plan area says, before and after a search (R11).

        The standing note asked for the button that had just been pressed --
        `No repair plan yet. "Suggest plan" derives one from the findings
        above` -- and stayed there above the result line reading `0 action(s)
        suggested`. The two statements contradicted each other, and only one
        of them was still true.

        DP-300. The first of the two is gone as well: the search runs itself
        once the findings arrive, so a note asking the reader to press a
        button that has already been pressed for them describes nothing.
        """
        if suggested:
            # DP-521. Nothing found is two different answers. On geometry
            # the mesher can take, the footer's Proceed uses it as it is;
            # on geometry it cannot, no repair closes the gap and the
            # other two choices are the way on.
            fatal, _engine = self._engineFatal()
            state = self._worstState([
                item['diagnostics']['readiness']['state']
                for item in (self._report or {}).get('geometries', ())])
            if fatal or state in _JUSTIFIED_STATES:
                return self.tr('No repair applies. See Wrap or Use as-is.')
            return self.tr('No repair needed. Proceed uses it as it is.')
        # DP-514. The search does not run itself -- it re-reads the whole
        # readiness report -- so the note names the press that runs it, in
        # one line rather than two.
        #
        # DP-521. That line only repeated the press beside it, whose own
        # label and description say it, so before a search it is empty.
        return ''

    def _buildRepairTab(self, parent):
        """The findings, and what can be done about them, in that order.

        DP-300. This is where both moved to. The readiness verdict and the
        findings table opened the page, above the three choices they exist to
        inform, and the table held a floor of five rows whether or not it had
        five rows -- so a case with one finding drew four rows of nothing and
        pushed `Repair`, `Wrap` and `Use as-is` off the first screenful. They
        are inside the choice they belong to now, and nothing reserves height
        for rows it does not have.
        """
        tab = _ChoicePage(parent)
        layout = QVBoxLayout(tab)
        # DP-344. This page and its two neighbours took the house margin
        # above the first row and below the last, inside a tab pane that
        # already insets its pages and above controls that carry their own
        # vertical room -- 16 px of dead height on the tallest step of the
        # column, which is 12 px more than the small screen had to spare
        # once the application is wearing the theme it ships with. The side
        # inset stays: that one keeps the controls off the pane border.
        layout.setContentsMargins(FORM_MARGIN, MARGIN_NONE,
                                  FORM_MARGIN, MARGIN_NONE)
        # DP-300. What the banner used to say, said where the reader is
        # already deciding what to do about it rather than above the choice.
        self._readinessNote = QLabel(tab)
        self._readinessNote.setObjectName('readinessNote')
        self._readinessNote.setWordWrap(True)
        verdict = QHBoxLayout()
        verdict.setContentsMargins(0, 0, 0, 0)
        verdict.addWidget(self._readinessNote, 1)
        # DP-513/514. `Details…` was a fifth button in the row of presses
        # that change the geometry, and it changes nothing: it reads the
        # records behind the verdict. It sits beside the verdict it
        # explains, and it is where the identity tree went.
        self._detailsButton = QPushButton(self.tr('Details…'), tab)
        self._detailsButton.setObjectName('preparationDetails')
        self._detailsButton.setAccessibleDescription(self.tr(
            'Show the readiness report, the repair plan as the mesher '
            'receives it, and the stable identity of every body and patch.'))
        self._detailsButton.clicked.connect(self._showDetails)
        fit_to_text(self._detailsButton)
        verdict.addWidget(self._detailsButton, 0, Qt.AlignmentFlag.AlignTop)
        layout.addLayout(verdict)

        self._findings = QTableWidget(0, 6, tab)
        self._findings.setObjectName('readinessFindings')
        self._findings.setHorizontalHeaderLabels([
            self.tr('Geometry'), self.tr('Finding'), self.tr('Count'),
            self.tr('Size'), self.tr('Severity'), self.tr('Repair actions')])
        self._findings.setEditTriggers(
            QAbstractItemView.EditTrigger.NoEditTriggers)
        self._findings.setTabKeyNavigation(False)
        self._findings.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows)
        self._findings.setSelectionMode(
            QAbstractItemView.SelectionMode.SingleSelection)
        self._findings.itemSelectionChanged.connect(self._highlightFinding)
        self._findings.verticalHeader().setVisible(False)
        self._fitFindingColumns()
        self._findings.setMinimumHeight(0)
        # MF20: as tall as its rows (8 at most), but it reserves no floor: the
        # fit is a ceiling, so an empty table is a header and the empty-state
        # label below says why.
        autofit_table(self._findings, 8)
        self._findings.setMinimumHeight(0)
        _model = self._findings.model()
        for _signal in (_model.rowsInserted, _model.rowsRemoved,
                        _model.modelReset, _model.layoutChanged):
            _signal.connect(lambda *_a: self._releaseFindingsFloor())
        layout.addWidget(self._findings)
        # C4. An empty table is a header over a blank rectangle: it says
        # neither "nothing is wrong" nor "nothing has been checked yet".
        self._findingsEmpty = QLabel(self.tr(
            'No readiness findings. Nothing here needs repairing.'), tab)
        self._findingsEmpty.setObjectName('readinessFindingsEmpty')
        self._findingsEmpty.setWordWrap(True)
        self._findingsEmpty.setVisible(False)
        layout.addWidget(self._findingsEmpty)

        self._bodyTree = QTreeWidget(tab)
        self._bodyTree.setObjectName('geometryRepairBodyTree')
        self._bodyTree.setHeaderLabels([self.tr('Assembly / body / patch'),
                                        self.tr('Stable identity')])
        self._bodyTree.setAccessibleName(self.tr('CAD assembly repair body tree'))
        # E8. The identity column held a full uuid and took the width to show
        # it, while the part names beside it -- the only column anyone reads --
        # were elided to `pip...`. The name gets the room now; the identity is
        # shortened in place and keeps the whole value in its tooltip, where it
        # can still be read and copied.
        self._bodyTree.header().setSectionResizeMode(
            0, QHeaderView.ResizeMode.Stretch)
        self._bodyTree.header().setSectionResizeMode(
            1, QHeaderView.ResizeMode.ResizeToContents)
        # DP-513. The tree took a standing band of the Repair tab for a
        # column of truncated uuids -- `3f2a9c1e…` beside `Body 1` -- that
        # nobody decides a repair from (the user marked it `Not
        # Required`). It is kept, filled on every report, and shown on
        # `Details…`, where a reader diagnosing a patch goes.
        self._bodyTree.setVisible(False)
        # Plan 26 WP7.4 adds the risk band; WP7.2 made the Action cell
        # read-only, because a user could overtype a suggested row's Action
        # with any registered id and Preview would run it.
        #
        # DP-300. The table is gone, and with it a four-row floor and a cell
        # of raw JSON the reader was expected to edit by hand. One card per
        # action: the readable name on its own checkbox, the surfaces it acts
        # on beneath, and one typed editor per parameter. The operation id
        # and the plan as the facade will receive it are on `Details`.
        self._planActions = []
        self._planArea = QWidget(tab)
        self._planArea.setObjectName('geometryRepairPlan')
        self._planLayout = QVBoxLayout(self._planArea)
        self._planLayout.setContentsMargins(0, 0, 0, 0)
        self._planArea.setVisible(False)
        layout.addWidget(self._planArea)
        self._planEmpty = QLabel(self._planEmptyText(suggested=False), tab)
        self._planEmpty.setObjectName('geometryRepairPlanEmpty')
        self._planEmpty.setWordWrap(True)
        layout.addWidget(self._planEmpty)
        # B1/B2/B3. Four buttons sharing a narrow panel were each squeezed
        # below their own label: `uggest pla`, `pply as new revisio`,
        # `ancel running preparatio`. No button is drawn narrower than its text
        # now, and the row wraps to a second line rather than clipping.
        #
        # DP-514. Five presses shared this row. `Details…` reads and moved
        # beside the verdict; `Cancel` stops a job and shows only while one
        # runs; `Find repair actions` fills the plan and goes once the plan
        # is on screen, since Preview and Apply act on that plan. What is
        # left is the search, the dry run and the press that writes.
        #
        # DP-521. Even three was one too many at a time. Before a search,
        # Preview and Apply ran the search themselves (`_editedPlan`) and so
        # were a second and third `Find`; after a search that found nothing
        # they stood under `nothing to preview or apply`. Each state now
        # shows only the presses that act in it (`_syncPlanButtons`).
        buttons = FlowLayout()
        pressed = []
        for text, slot, description in (
                # DP-301. `Apply as new revision…` did the work and stopped;
                # the press that finishes this step says so and moves on.
                (self.tr('Apply repairs and proceed'), self._applyRepairPlan,
                 self.tr('Write the checked repairs as a new geometry '
                         'revision and open the next step.')),
                (self.tr('Preview'), self._previewRepair,
                 self.tr('Run the checked repairs without writing them.')),
                (self.tr('Find repair actions'), self._suggestRepair,
                 self.tr('Search the findings above for repairs this '
                         'geometry can run.'))):
            button = QPushButton(text, tab)
            # DP-186. The button is spoken by the words painted on it; the
            # sentence explaining it is a description, not a second name.
            button.setAccessibleDescription(description)
            button.clicked.connect(slot)
            fit_to_text(button)
            buttons.addWidget(button)
            pressed.append(button)
        self._applyButton, self._previewButton, self._findButton = pressed
        layout.addLayout(buttons)
        self._syncPlanButtons(searched=False, actions=False)
        # DP-300/PREP-03. One line, not a pane of JSON: what the preview or
        # the apply came to. The document itself is behind `Details`.
        self._repairReport = QLabel(tab)
        self._repairReport.setObjectName('geometryRepairResult')
        self._repairReport.setWordWrap(True)
        layout.addWidget(self._repairReport)
        self._repairMessage = self._refusalLabel(tab)
        layout.addWidget(self._repairMessage)
        return tab

    def _refusalLabel(self, tab):
        """Where a refused proceed is said, on the choice that was pressed.

        DP-301. The footer says it in the status bar because that is where the
        footer lives. A control on the page is somewhere else entirely, and a
        sentence ten seconds long at the bottom of the window is not an
        answer to a press halfway up it.
        """
        label = QLabel(tab)
        label.setObjectName('preparationRefusal')
        label.setWordWrap(True)
        label.setProperty('foammeshStatus', 'error')
        label.setVisible(False)
        return label

    async def _runPreparation(self, operation, parameters):
        """Run one preparation job, with its cancel shown while it runs."""
        self._preparationJobs += 1
        self._cancelButton.setVisible(True)
        try:
            return await app.facadeClient.run(operation, parameters)
        finally:
            self._preparationJobs -= 1
            self._cancelButton.setVisible(self._preparationJobs > 0)

    @qasync.asyncSlot()
    async def _cancelPreparation(self):
        result = (await app.facadeClient.run('geometry.prepare.cancel', {})).payload
        self._repairReport.setText(self.tr('Cancellation: {0}').format(
            humanise_option(result.get('state', 'idle'))))

    def _buildWrapTab(self, parent):
        tab = _ChoicePage(parent)
        layout = QVBoxLayout(tab)
        # DP-344, as on the Repair tab: no dead margin above the first
        # row or below the last.
        layout.setContentsMargins(FORM_MARGIN, MARGIN_NONE,
                                  FORM_MARGIN, MARGIN_NONE)
        limitation = QLabel(self.tr(
            'Uniform-grid wrap changes geometry. Memory grows cubically and sharp edges may round.'), tab)
        limitation.setWordWrap(True)
        layout.addWidget(limitation)
        controls = SheetForm()
        controls.setContentsMargins(0, 0, 0, 0)
        self._wrapResolution = CompactSpinBox(tab)
        self._wrapResolution.setRange(16, 256)
        self._wrapResolution.setValue(64)
        from foammesh.core import display_unit
        self._lengthBoxes = []
        self._lengthLabels = []
        display_unit.subscribe(self._displayUnitChanged)
        self._wrapGap = self._optionalDistance(tab)
        self._wrapDeviation = self._optionalDistance(tab)
        self._wrapSmoothing = CompactDoubleSpinBox(tab)
        self._wrapSmoothing.setRange(0, 1)
        self._wrapSmoothing.setSingleStep(.1)
        self._wrapSmoothing.setValue(1.0)
        self._wrapMinComponent = CompactSpinBox(tab)
        self._wrapMinComponent.setRange(0, 10_000_000)
        self._wrapMinComponent.setValue(27)
        self._wrapMode = QComboBox(tab)
        self._wrapMode.addItem(self.tr('External flow'), 'external')
        self._wrapMode.addItem(self.tr('Internal flow'), 'internal')
        # DP-9157. A minimum width: the sheet's rows would otherwise let
        # the box shrink and show `External ...`.
        self._wrapMode.setMinimumWidth(max(
            self._wrapMode.fontMetrics().horizontalAdvance(
                self._wrapMode.itemText(index))
            for index in range(self._wrapMode.count())) + 48)
        # DP-7718. Typed in the project's unit, handed over in metres.
        self._wrapSeeds = LengthPointsEdit(tab)
        self._wrapSeeds.setPlaceholderText('x,y,z; x,y,z')
        # DP-164. Every row ends with a unit column, whether or not the row
        # has a unit, so the boxes all end at one x -- the rule the
        # registry-built forms have followed since DP-156.
        # DP-300/PREP-05. What decides the grid, together: which side of the
        # surface is being wrapped, how fine the grid is, and how far the
        # wrap may stray from the geometry. Smoothing and the component
        # filter are tuning, and they used to sit between the tolerances and
        # the flow mode -- so the two settings that answer the same question
        # were three rows apart with a strength and a cell count between.
        for label, control, unit in (
                (self.tr('Flow mode'), self._wrapMode, ''),
                (self.tr('Base resolution'), self._wrapResolution, 'cells'),
                (self.tr('Maximum gap'), self._wrapGap, 'length'),
                (self.tr('Maximum deviation'), self._wrapDeviation, 'length'),
                (self.tr('Fluid seeds'), self._wrapSeeds, 'length')):
            controls.addRow(label, self._lengthCell(control) if unit == 'length'
                            else unit_cell(control, unit))
        layout.addLayout(controls)

        self._wrapAdvanced = QWidget(tab)
        self._wrapAdvanced.setObjectName('wrapAdvancedOptions')
        advanced = SheetForm(self._wrapAdvanced)
        advanced.setContentsMargins(0, 0, 0, 0)
        self._wrapSmallestFeature = self._optionalDistance(self._wrapAdvanced)
        self._wrapSmallestFeature.setObjectName('wrapSmallestFeature')
        self._wrapSmallestFeature.setToolTip(self.tr(
            'Grid spacing is half this value and overrides Base resolution'))
        advanced.addRow(self.tr('Smoothing strength'),
                        unit_cell(self._wrapSmoothing, 'fraction'))
        advanced.addRow(self.tr('Minimum component cells'),
                        unit_cell(self._wrapMinComponent, 'cells'))
        advanced.addRow(self.tr('Smallest feature to preserve'),
                        self._lengthCell(self._wrapSmallestFeature))
        # DP-7946. Over both columns, and never less tall than its lines.
        precedence = QLabel(self.tr(
            'At 0 the base resolution sets the grid. A value here sets it '
            'from the smallest feature instead.'), self._wrapAdvanced)
        precedence.setObjectName('wrapPrecedence')
        precedence.setWordWrap(True)
        self._wholeText = _WholeText(precedence)
        advanced.addRow(precedence)
        align_unit_column((controls, advanced))
        # DP-300/DP-287. A fold that hides settings is a fold the reader has
        # to open to find out whether it matters. The band opens with the
        # page and can be closed; the toggle it replaces was a bare
        # `Advanced options` arrow that started shut over one row.
        self._wrapAdvancedHeader = FolderHeader(self.tr('Advanced'), tab)
        self._wrapAdvancedHeader.setObjectName('wrapAdvancedOptionsHeader')
        self._wrapAdvancedHeader.setAccessibleName(
            self.tr('Advanced wrap options'))
        layout.addWidget(self._wrapAdvancedHeader)
        layout.addWidget(self._wrapAdvanced)
        # W-O2: the `setChecked(True)` that used to sit here is now the
        # default every `FolderHeader` carries.
        self._wrapAdvancedHeader.setContents(self._wrapAdvanced)
        buttons = FlowLayout()
        for text, slot, description in (
                # DP-301. The press that finishes this step says it does.
                (self.tr('Apply wrap and proceed'), self._applyWrap,
                 self.tr('Write the wrap as a new geometry revision and open '
                         'the next step.')),
                (self.tr('Build coarse preview'), self._estimateWrap,
                 self.tr('Wrap at a coarse grid and report what it comes '
                         'to, without writing anything.'))):
            button = QPushButton(text, tab)
            button.setAccessibleDescription(description)
            button.clicked.connect(slot)
            fit_to_text(button)
            buttons.addWidget(button)
        layout.addLayout(buttons)
        self._wrapPreview = QLabel(tab)
        self._wrapPreview.setObjectName('wrapPreviewSummary')
        self._wrapPreview.setWordWrap(True)
        layout.addWidget(self._wrapPreview)
        self._wrapMessage = self._refusalLabel(tab)
        layout.addWidget(self._wrapMessage)
        self._wrapAsBuilt = AsBuilt(tab)
        return tab

    def _wrapSizingParameters(self):
        parameters = {'resolution': self._wrapResolution.value()}
        if self._wrapSmallestFeature.value() > 0:
            parameters['smallest_feature'] = self._metres(self._wrapSmallestFeature)
        return parameters

    def _buildUseTab(self, parent):
        """Say what accepting the geometry means, and show that it happened.

        F9. This was a tall empty tab with one right-aligned button floating in
        the middle of it -- no heading, and no statement anywhere of what
        pressing it commits to. F2. Pressing it then looked like nothing had
        happened: the decision was recorded, the page refreshed, and the tab it
        was pressed on said exactly what it had said before.
        """
        tab = _ChoicePage(parent)
        layout = QVBoxLayout(tab)
        # DP-344, as on the Repair tab: no dead margin above the first
        # row or below the last.
        layout.setContentsMargins(FORM_MARGIN, MARGIN_NONE,
                                  FORM_MARGIN, MARGIN_NONE)
        heading = QLabel(self.tr('Use the geometry without preparing it'), tab)
        font = heading.font()
        font.setBold(True)
        heading.setFont(font)
        layout.addWidget(heading)
        note = QLabel(self.tr(
            'This records a decision and freezes the current revision as the '
            'geometry the meshers read. The findings above are not repaired '
            'and no new revision is written. Geometry the checks call blocked '
            'or wrap-recommended asks for a written reason first, which is '
            'kept with the decision. Repairing or wrapping later replaces '
            'it.'), tab)
        note.setObjectName('geometryAsIsSemantics')
        note.setWordWrap(True)
        # DP-515. The paragraph is what the press commits to, read once;
        # it stood open above the state line and the button on every visit.
        # It holds no setting, so the fold may open closed.
        self._asIsDetails = FolderHeader(self.tr('Details'), tab)
        self._asIsDetails.setObjectName('geometryAsIsDetails')
        self._asIsDetails.setAccessibleName(
            self.tr('What using the geometry as-is records'))
        layout.addWidget(self._asIsDetails)
        layout.addWidget(note)
        self._asIsDetails.setContents(note)
        self._asIsDetails.setChecked(False)
        self._asIsState = QLabel(tab)
        self._asIsState.setObjectName('geometryAsIsState')
        self._asIsState.setWordWrap(True)
        layout.addWidget(self._asIsState)
        self._asIsMessage = self._refusalLabel(tab)
        layout.addWidget(self._asIsMessage)
        # DP-515. One sentence beside the press when it is switched off; the
        # full reason is the state line above.
        self._asIsBlockedNote = QLabel(self.tr(
            'The surface must be closed or repaired before meshing.'), tab)
        self._asIsBlockedNote.setObjectName('geometryAsIsBlockedNote')
        self._asIsBlockedNote.setWordWrap(True)
        self._asIsBlockedNote.setVisible(False)
        # DP-9237. On its own row, over the whole width.
        layout.addWidget(self._asIsBlockedNote)
        buttons = QHBoxLayout()
        # DP-301. MEASURED: `Use geometry as-is` recorded the decision, froze
        # a revision and refreshed this tab -- and the reader, having pressed
        # the control that finishes preparation, was still on preparation and
        # had to find the footer and press Proceed as well. The label says
        # where the press goes, and the press goes there.
        button = QPushButton(self.tr('Use as-is and proceed'), tab)
        button.setAccessibleDescription(self.tr(
            'Record the decision, freeze the current revision and open the '
            'next step.'))
        button.clicked.connect(self._recordAsIs)
        # DP-126. Held so the state line below can switch it off when the
        # chosen mesher cannot read this geometry at all.
        self._asIsButton = button
        fit_to_text(button)
        buttons.addStretch(1)
        buttons.addWidget(button)
        layout.addLayout(buttons)
        layout.addStretch(1)
        return tab

    def _engineFatal(self):
        """The findings the chosen mesher cannot read past, and its name.

        DP-126. `blocked` is overridable on a written reason, which is right
        where the block is a judgement and wrong where it is a fact about the
        engine: no sentence closes a hole in a surface. DP-125 taught the
        Prepare command to refuse those, so this page has to stop offering
        them -- otherwise the user writes a justification and is told
        afterwards that it did not count.
        """
        kinds, engines = set(), set()
        for item in (self._report or {}).get('geometries', ()):
            readiness = (item.get('diagnostics', {}).get('readiness') or {})
            fatal = readiness.get('engine_fatal') or ()
            if fatal:
                kinds.update(fatal)
                engines.add(readiness.get('engine'))
        engine = engines.pop() if len(engines) == 1 else None
        return sorted(kinds), engine

    def _toldFindings(self, fatal=None):
        """What the findings say themselves gets the geometry through.

        DP-6678. A finding with a ``remedy`` is not a fault of the surface
        to repair or wrap: its message says what it is and what to do (a
        sheet in the same CAD file as its solid, on Gmsh: "import each
        surface inside a region as a file of its own"). MEASURED: that
        message was the tooltip of the finding's row and nothing else, and
        the page said "Repair or wrap it on the tabs to the left".

        The messages, each once, in the table's order. With *fatal* (the
        kinds the mesher cannot read past): ``None`` unless, geometry by
        geometry, every finding the mesher cannot read past is such a
        finding. A hole in one geometry is not excused by the sheet of
        another.
        """
        messages, every = [], True
        for item in (self._report or {}).get('geometries', ()):
            diagnostics = item.get('diagnostics', {})
            told = set()
            for finding in diagnostics.get('findings', ()):
                if not (finding.get('count') and finding.get('remedy')
                        and finding.get('message')):
                    continue
                told.add(str(finding.get('kind')))
                text = display_unit.in_text(finding['message'])
                if text not in messages:
                    messages.append(text)
            stopped = (diagnostics.get('readiness') or {}).get(
                'engine_fatal') or ()
            if not set(stopped) <= told:
                every = False
        if fatal is not None and not (every and messages):
            return None
        return messages

    def _engineFatalSentence(self, fatal, engine):
        """The one sentence said about a mesher that cannot read this at all.

        DP-246. The wizard refuses the same geometry the tab refuses, so it
        says the same thing. Two wordings for one fact is two things to keep
        true, and the reader who meets one and then the other has to work out
        whether they mean the same.
        """
        told = self._toldFindings(fatal)
        if told:
            # DP-6678. Nothing to repair and nothing to wrap: the findings
            # say what to do.
            return ' '.join(told)
        if fatal == ['inconsistent_orientation']:
            return self.tr(                                     # DP-9143
                'The faces of this surface are wound two ways, and Gmsh '
                'cannot mesh it. On the Repair tab apply "Point every '
                'triangle the same way".')
        return self.tr(
            'This geometry cannot be meshed by {0} as it is: {1}. No '
            'acknowledgement changes that. Repair or wrap it on the tabs '
            'to the left, or choose the other mesher.').format(
                humanise_option(engine) if engine
                else self.tr('the chosen mesher'),
                ', '.join(kind.replace('_', ' ') for kind in fatal))

    def _decisionHolds(self) -> bool:
        """Whether a recorded decision matches what is loaded."""
        try:
            preparation = query(app.facadeClient, 'workflow.status').payload[
                'geometry_preparation']
        except (FacadeError, KeyError, OSError, RuntimeError, ValueError):
            return False
        return bool(preparation.get('current')
                    and preparation.get('decision') not in (None, 'undecided'))

    def _updateAsIsState(self):
        """Report the preparation decision on the tab that records it (F2)."""
        state = getattr(self, '_asIsState', None)
        if state is None:
            return
        fatal, engine = self._engineFatal()
        button = getattr(self, '_asIsButton', None)
        if button is not None:
            button.setEnabled(not fatal)
        blocked = getattr(self, '_asIsBlockedNote', None)
        # DP-9392: once a decision holds for what is loaded (an accepted
        # wrap), the refusal of the surface it replaced is not said.
        if fatal and self._decisionHolds():
            fatal = []
        if blocked is not None:
            blocked.setVisible(bool(fatal))
        if fatal:
            state.setText(display_unit.in_text(
                self._engineFatalSentence(fatal, engine)))
            return
        try:
            status = query(app.facadeClient, 'workflow.status').payload
            preparation = status['geometry_preparation']
        except (FacadeError, KeyError, OSError, RuntimeError, ValueError):
            state.setText('')
            return
        decision = str(preparation.get('decision') or 'undecided')
        if decision == 'undecided':
            state.setText(self.tr('No preparation decision recorded yet.'))
        elif preparation.get('current'):
            state.setText(self.tr(
                'Recorded: {0}. The prepared geometry matches what is loaded, '
                'so meshing can proceed.').format(decision.replace('_', ' ')))
        else:
            state.setText(self.tr(
                'Recorded: {0}, but the geometry has changed since. Record a '
                'decision again before meshing.').format(
                    decision.replace('_', ' ')))

    def _optionalDistance(self, parent):
        # UXB9 (#36). A distance is typed in the project display unit; the
        # request still carries metres (`_metres`).
        control = LengthDoubleSpinBox(parent)
        control.setDecimals(8)
        control.setRange(0, 1e12 / control.per)
        control.setSpecialValueText(self.tr('By resolution'))
        # DP-9157: wide enough for the words it opens with
        control.setMinimumWidth(control.fontMetrics().horizontalAdvance(
            control.specialValueText()) + 48)
        control.setToolTip(self.tr('At 0 it follows the base resolution'))
        self._lengthBoxes.append(control)
        return control

    @staticmethod
    def _metres(control) -> float:
        return control.metres()

    def _lengthCell(self, control):
        """The box and a unit label that follows the display unit."""
        from foammesh.core import display_unit
        from foammesh.view.theming.metrics import UnitLabel
        cell = unit_cell(control, display_unit.current())
        self._lengthLabels.append(cell.findChild(UnitLabel))
        return cell

    def _displayUnitChanged(self):
        from foammesh.core import display_unit
        try:
            for control in self._lengthBoxes:
                metres = control.metres()
                blocked = control.blockSignals(True)
                control.per = display_unit.metres_per_unit()
                control.setRange(0, 1e12 / control.per)
                control.setMetres(metres)
                control.blockSignals(blocked)
            for label in self._lengthLabels:
                label.setText(display_unit.current())
        except RuntimeError:
            pass  # the widgets went with their page

    # -- DP-6736: the lock, read-only and with its unlock on the page ------- #

    STEP_ID = 'setup.preparation'

    def _disableStep(self):
        self._readOnly.setLocked(True)
        if self._lockChip.state() != CONFIRM:
            self._lockChip.setState(LOCKED)
        self._lockChip.setVisible(True)

    def _enableStep(self):
        self._readOnly.setLocked(False)
        self._lockChip.setState(LOCKED)
        self._lockChip.setVisible(False)
        self._widget.setEnabled(True)

    def isReadOnly(self) -> bool:
        return self._readOnly.isLocked()

    def _staysLiveWhenLocked(self, widget) -> bool:
        """DP-8007. A locked page still folds and unfolds, as every other
        page does: that changes what is on screen, never a setting."""
        return (widget is self._lockChip
                or isinstance(widget, (FolderHeader, FoldedNote))
                or bool(widget.property('foammeshLiveWhenLocked')))

    def _lockReason(self) -> str:
        """DP-8007. What a refused press says: a job holds the page, or the
        step is finished, in the words of the other locked pages."""
        from foammesh.core.facade.facade import locked_message

        manager = getattr(getattr(app, 'window', None), '_stepManager', None)
        job = getattr(manager, 'stepHeldByJob', None)
        if callable(job) and job():
            return self.tr('The preparation cannot be changed while a job is '
                           'running.')
        return locked_message([self.tr('Preparation')], 'finished')

    def lockChip(self):
        return self._lockChip

    def _unlockAsk(self) -> tuple:
        manager = getattr(getattr(app, 'window', None), '_stepManager', None)
        engine_of = getattr(manager, '_lockEngineId', None)
        engine = (engine_of() if callable(engine_of) else None) or 'snappy'
        try:
            preview = query(app.facadeClient, 'mesh.workflow.unlock_preview',
                            {'engine_id': engine,
                             'task_id': self.STEP_ID}).payload or {}
        except Exception:                                    # noqa: BLE001
            preview = {}
        return unlock_ask_text(preview, self.STEP_ID)

    def _unlockFromChip(self) -> bool:
        manager = getattr(getattr(app, 'window', None), '_stepManager', None)
        unlock = getattr(manager, '_unlockFromChip', None)
        return bool(unlock(self.STEP_ID)) if callable(unlock) else False

    # -- the Gmsh import and healing section (Plan 54 W2) ------------------- #

    def setEngine(self, engine_id) -> None:
        """Show the import and healing section on the mesher that asks.

        Only Gmsh has an import stage; snappyHexMesh is handed a surface and
        starts from it.
        """
        from foammesh.view.engine_context import WHEN_GMSH, engine_holds

        engine_id = str(engine_id or '')
        if engine_id == self._engineId:
            self._rereadHealing()
            return
        self._engineId = engine_id
        wanted = engine_holds(engine_id, *WHEN_GMSH)
        if wanted and self._healingPanel is None:
            from foammesh.view.workflow_controls.field_group_page import (
                GmshHealingPanel)

            panel = GmshHealingPanel(app.facadeClient, self._healingBody)
            # DP-155/157. A section of a page does not scroll itself and
            # carries no commit pair of its own.
            panel.setEmbedded(True)
            self._healingLayout.addWidget(panel)
            self._healingPanel = panel
            panel.dirtyChanged.connect(
                lambda _dirty: self.editsChanged.emit())
        else:
            self._rereadHealing()
        self._healingHeader.setVisible(wanted)
        self._healingBody.setVisible(
            wanted and self._healingHeader.isChecked())

    def _rereadHealing(self) -> None:
        """DP-7649. Show what the case stores in the healing section.

        It was read again only when the mesher changed, so it showed neither
        an undo, a connected program's change nor the next case opened in
        the window. DP-339: a refresh keeps an uncommitted edit.
        """
        if self._healingPanel is not None:
            self._healingPanel.reload(discard_pending=False)

    def followStoredValues(self) -> None:
        """DP-7649. The case changed with this page on screen."""
        self._syncEngine()

    def forgetTypedValues(self) -> None:
        """DP-7649. The case is closed: what was typed and not saved goes
        with it. It was written into the next case opened in the window."""
        if self._healingPanel is not None:
            self._healingPanel.dropPending()
        # DP-8168. So do the way chosen, the wrap's numbers and what was
        # found: Use as-is stood in the next project, over the findings of
        # its geometry, and Proceed took that geometry unrepaired.
        self._choices.setCurrentIndex(0)
        self._wayUnread = True
        self._wrapAsBuilt.putBack()
        self._dropShownResult()

    def healingPanel(self):
        """The import and healing editors, or None while none are needed."""
        return self._healingPanel

    def healingHeader(self):
        """The disclosure that opens the import and healing section."""
        return self._healingHeader

    def hasPendingHealingEdits(self) -> bool:
        """True when the section holds an edit nobody has committed."""
        return self._healingPanel is not None and self._healingPanel.is_dirty

    async def savePendingHealing(self) -> bool:
        """Commit that section and say whether the case took it.

        DP-251. A section with no Apply of its own (DP-157) is committed by
        the press that leaves the page, and the press has to know the answer
        before it moves. True when there is nothing to write: no Gmsh, no
        section, no pending edit.
        """
        if self._healingPanel is None or not self._healingPanel.is_dirty:
            return True
        return bool(await self._healingPanel.save())

    async def save(self):
        """The page's own save writes the section (the footer awaits it)."""
        return await self.savePendingHealing()

    def hasUnsavedEdits(self) -> bool:
        return self.hasPendingHealingEdits()

    def saveRefusal(self) -> str:
        return str(getattr(self._healingPanel, 'last_save_refusal', '') or '')

    def _syncEngine(self) -> None:
        """Ask which mesher the case has and follow it.

        A page that has no session, or a client that does not answer, leaves
        the section as it is rather than guessing.
        """
        from foammesh.view.engine_context import configured_engine

        try:
            engine_id = configured_engine(app)
        except Exception:  # noqa: BLE001 - the page must still draw
            return
        self.setEngine(str(engine_id or ''))

    def load(self):
        self._loaded = True
        self.refresh()

    def holdReport(self, on: bool) -> None:
        """DP-8103. No report is asked for while geometry is on its way into
        the case. It was asked for between an import and the rows of what was
        imported, and those waited 40 to 80 s until a large surface was
        checked. The report left out is asked for when the hold ends."""
        held = getattr(self, '_reportHolds', 0)
        self._reportHolds = max(0, held + (1 if on else -1))
        if not self._reportHolds and getattr(self, '_reportOwed', False):
            # Next turn: a cancelled import still shows the files before it.
            QTimer.singleShot(0, self._widget, weak_slot(self._askOwedReport))

    def _askOwedReport(self) -> None:
        if (getattr(self, '_reportHolds', 0)
                or not getattr(self, '_reportOwed', False)):
            return
        self._reportOwed = False
        if self._loaded:
            self.refresh()

    def _checkingShown(self, task) -> None:
        """DP-8103. A check that takes a while is seen: whatever is changed
        or pressed meanwhile waits for it."""
        if task is None:
            return
        sign = ProgressDialog(self._widget, self.tr('Preparation'),
                              openDelay=1000, onViewport=True)
        sign.setLabelText(self.tr('Checking the geometry…'))
        sign.open()

        def done(_task):
            if shiboken6.isValid(sign):
                sign.close()
                sign.deleteLater()
        task.add_done_callback(done)

    def _followMesher(self) -> None:
        """DP-8114. The verdict is on one mesher: read it again when the case
        gets the other, by the form, by Undo or by another program."""
        if self._followsMesher:
            return
        from foammesh.view.engine_context import engine_context
        try:
            engine_context(app).engineChanged.connect(self._mesherChanged)
        except Exception:                                    # noqa: BLE001
            return
        self._followsMesher = True

    def _mesherChanged(self, *_args) -> None:
        client = app.facadeClient
        if (not shiboken6.isValid(self._widget) or client is None
                or not client.has_case()):
            return
        # Not one moment more under the name of the mesher before.
        self._readinessNote.setText(self.tr('Checking the geometry…'))
        if self._widget.isVisible():
            self.refresh()          # shown again, the page asks by itself

    async def show(self, isWorkingStep: bool, batchRunning: bool):
        self.refresh()
        await super().show(isWorkingStep, batchRunning)

    def isNextStepAvailable(self):
        if app.facadeClient is None or not app.facadeClient.has_case():
            return False
        status = query(app.facadeClient, 'workflow.status').payload
        return bool(status['geometry_preparation']['current'])

    # -- what Proceed may do (Plan 32 W3, DP-246/DP-247) -------------------- #

    def _blockingFindingKinds(self):
        """The findings worth naming in a refusal, in the table's own words.

        DP-247. `_renderReadiness` paints `humanise_option(kind)` in the
        Finding column, so a refusal that named the kind any other way would
        send the reader looking for a row that is not there. Errors are what
        a refusal is about; when a state is reached without one, every
        counted finding is named rather than none.
        """
        errors, counted = [], []
        for item in (self._report or {}).get('geometries', ()):
            for finding in item.get('diagnostics', {}).get('findings', ()):
                if not finding.get('count'):
                    continue
                name = humanise_option(finding['kind'])
                if name not in counted:
                    counted.append(name)
                if finding.get('severity') == 'error' and name not in errors:
                    errors.append(name)
        return errors or counted

    def _reasonsWithoutFinding(self, state) -> str:
        """DP-8389. Why a geometry is in *state* though none of its checks
        found anything: one with no triangles was "Blocked: The findings
        listed above" over a list without one error."""
        said = []
        for item in (self._report or {}).get('geometries', ()):
            diagnostics = item.get('diagnostics') or {}
            readiness = diagnostics.get('readiness') or {}
            if readiness.get('state') != state or any(
                    finding.get('count')
                    for finding in diagnostics.get('findings') or ()):
                continue
            reasons = ' '.join(readiness.get('reasons') or ()).rstrip('.')
            if reasons:
                said.append(f'{item.get("name") or self.tr("geometry")}: '
                            f'{reasons}')
        return '; '.join(said)

    def _preparationRefusal(self, state, stale):
        """Why Proceed stayed here, what is wrong, and where it is fixed."""
        if not stale:
            leak = self._wrapWentInside()
            if leak:
                return leak                                 # DP-9254
        kinds = self._blockingFindingKinds()
        named = (', '.join(kinds) if kinds
                 else self._reasonsWithoutFinding(state)
                 or self.tr('The findings listed above'))
        if self._choices.currentIndex() == 1 \
                and not getattr(self, '_justWrapped', False):
            # DP-9236. Wrap is chosen, and Proceed does not wrap.
            sentence = self.tr(
                '{0}: this must be fixed before meshing. Proceed does not '
                'wrap: press Apply wrap and proceed.').format(named)
        elif state == 'wrap_recommended':
            sentence = self.tr(
                '{0}: a wrap is recommended before meshing. Build one on '
                'the Wrap tab, or accept the geometry on the Use as-is tab '
                'with a written reason.').format(named)
        else:
            sentence = self.tr(
                '{0}: this must be fixed before meshing. Apply a plan on '
                'the Repair tab, wrap it on the Wrap tab, or accept the '
                'geometry on the Use as-is tab with a written reason.'
            ).format(named)
        if stale:
            return self.tr(
                'The recorded decision no longer applies: the geometry has '
                'changed since it was taken. ') + sentence
        return sentence

    def _wrapWentInside(self) -> str:
        """DP-9254. The wrap leaked: that finding's own sentence says it and
        what to change, in place of the edges it left."""
        for item in (self._report or {}).get('geometries', ()):
            for finding in item.get('diagnostics', {}).get('findings', ()):
                if (finding.get('kind') == 'wrap_went_inside'
                        and finding.get('severity') == 'error'):
                    return display_unit.in_text(finding.get('message') or '')
        return ''

    def _acceptedAsIsSentence(self, stale, state='ready', repaired=False):
        """What was decided on the reader's behalf, said where they can see.

        Two states reach here. `ready` found nothing at all, and `repairable`
        found something a plan could tidy but nothing that has to be tidied
        before a mesher will read the surface -- which is why neither needs a
        written reason. Saying `nothing that needs repairing` on the second
        of those would contradict the findings table standing above it, so
        the sentence says which of the two it was.
        """
        # Plan 40 UXB1 (#14). This lands in the status bar, which a 1280 px
        # window cuts at about 90 characters; the revision is on the page.
        if repaired:
            # DP-8102. The press before this one repaired it.
            return self.tr('The repaired geometry is accepted.')
        if stale:
            return self.tr(
                'Geometry changed since the last decision: accepted as it '
                'is again.')
        if state == 'repairable':
            return self.tr(
                'Geometry accepted as it is: nothing that must be fixed '
                'before meshing.')
        return self.tr('Geometry accepted as it is: nothing needs repairing.')

    def preparationVerdict(self):
        """What Proceed may do about preparation, or None if this cannot say.

        None is not a refusal and not a permission: it means this page holds
        no readiness report or has no case to ask about, and the caller
        should fall back to whatever it did before. Every other answer is
        decided from the report on screen, so the wizard and the page cannot
        disagree about the same geometry.
        """
        if app.facadeClient is None or not app.facadeClient.has_case():
            return None
        if not self._report:
            return None
        try:
            status = query(app.facadeClient, 'workflow.status').payload
            preparation = status['geometry_preparation']
        except (FacadeError, KeyError, OSError, RuntimeError, ValueError):
            return None
        decision = str(preparation.get('decision') or 'undecided')
        recorded = decision != 'undecided'
        if recorded and preparation.get('current'):
            return PreparationVerdict(True, False, False, 'ready', '')
        # A decision taken about a revision that is no longer loaded is not
        # a decision about this one (Plan 32 W3, point 3).
        stale = recorded
        fatal, engine = self._engineFatal()
        if fatal:
            said = self._wrapWentInside() or self._engineFatalSentence(
                fatal, engine)
            if self._choices.currentIndex() == 1 \
                    and not self._wrapWentInside():
                said += ' ' + self.tr(
                    'Proceed does not wrap: press Apply wrap and proceed.')
            return PreparationVerdict(False, False, stale, 'blocked', said)
        state = self._worstState([
            item['diagnostics']['readiness']['state']
            for item in self._report.get('geometries', [])])
        if state in _JUSTIFIED_STATES:
            return PreparationVerdict(False, False, stale, state,
                                      self._preparationRefusal(state, stale))
        return PreparationVerdict(False, True, stale, state,
                                  self._acceptedAsIsSentence(
                                      stale, state, self._justRepaired))

    async def acceptGeometryAsIs(self):
        """Record the as-is decision and freeze the revision. One press.

        The same two operations `_recordAsIs` submits, in the same order,
        with the same parameters -- there is no third way to prepare a
        geometry, and nothing downstream can tell which control asked. The
        tab chains them through callbacks because it is driven from a
        synchronous Qt slot; the wizard is already async, so it awaits them.

        Answers None when both landed, or the reason the first one did not.
        """
        parameters = {'decision': 'as_is'}
        try:
            await app.facadeClient.run(
                'geometry.preparation.decide', dict(parameters))
            try:
                await app.facadeClient.run(
                    'geometry.prepared.create',
                    {'preparation': dict(parameters)})
            except FacadeError as error:
                if not self._meshedFromPrepared(error):
                    raise
        except (FacadeError, OSError, RuntimeError, ValueError) as error:
            if was_cancelled(error):
                return self._preparingCancelled()
            detail = (getattr(error, 'details', None) or {}).get(
                'error', str(error))
            return self._plainProceedRefusal(str(detail))
        self._justRepaired = False
        return None

    @staticmethod
    def _preparingCancelled() -> str:
        """DP-8113. The person cancelled: nothing is wrong, and the advice to
        go to the Use as-is tab is not for them."""
        return QCoreApplication.translate(
            'GeometryRepairPage', 'Preparing the geometry was cancelled. The '
            'geometry is as it was before; press Proceed to go on.')

    @staticmethod
    def _meshedFromPrepared(error) -> bool:
        """DP-8003. Whether *error* refused to prepare geometry again that a
        run already prepared and meshed: a locked step then protects the very
        revision asked for, and nothing is left to do."""
        if getattr(error, 'code', '') != 'task_locked':
            return False
        try:
            return bool(query(app.facadeClient,
                              'geometry.prepared.current').payload['selected'])
        except (FacadeError, KeyError, OSError, RuntimeError, ValueError):
            return False

    def _plainProceedRefusal(self, detail: str) -> str:
        """DP-7095. The refusal of the as-is decision, in words.

        The facade names its request field (``ack_reason``) and speaks of
        using the geometry as-is; after a wrap the person chose neither. Say
        what is blocked and what to do.
        """
        if 'ack_reason' not in detail:
            return detail
        if getattr(self, '_justWrapped', False):
            return self.tr(
                'The wrapped surface is still not ready for meshing: the '
                'readiness check reports it as blocked. Open Details… for '
                'what it found, then wrap again with a larger maximum gap '
                '(wider than the opening it has to close) or a finer base '
                'resolution.')
        return self.tr(
            'The geometry is still not ready for meshing: the readiness '
            'check reports it as blocked. Repair or wrap it, or use it as '
            'it is on the Use as-is tab with a written reason.')

    def asIsFailureText(self, failure) -> str:
        """DP-7198. The whole sentence for an as-is step that was refused.

        The footer used to append "Record a decision on the "Use as-is"
        tab." to whatever came back. After a wrap that is the advice DP-7095
        took out, and the reason already ended in a full stop, so the line
        read "...base resolution.. Record a decision on the 'Use as-is'
        tab." The reason is now said once, with one full stop, and the
        Use as-is pointer only where the person did not wrap and the reason
        does not already give it.
        """
        if failure == GeometryRepairPage._preparingCancelled():
            return failure
        reason = str(failure or '').strip().rstrip('.').rstrip()
        if getattr(self, '_justWrapped', False):
            return f'{reason}.' if reason else self.tr(
                'The wrapped surface is still not ready for meshing.')
        if 'Use as-is' in reason:
            return f'{reason}.'
        return self.tr(
            'The geometry was not prepared: {0}. Record a decision on the '
            '"Use as-is" tab.').format(reason or self.tr('no reason given'))

    async def runInBatchMode(self):
        return self.isNextStepAvailable()

    # -- what the page holds but does not print (DP-300) --------------------- #

    def _detail(self, key: str, payload) -> bool:
        """Keep a record the reader can open, and say whether it is whole.

        DP-89. Some payloads carry a live CAD shape that no serialiser can
        write down. That used to raise out of the slot that was previewing a
        repair, which killed the repair; the record is kept either way, the
        dialog renders what it can, and the caller is told so it can say so.
        """
        self._details[str(key)] = payload
        try:
            json.dumps(payload, sort_keys=True)
        except (TypeError, ValueError):
            return False
        return True

    def _showDetails(self):
        """Show the records behind this step, as the mesher receives them."""
        records = dict(self._details)
        if self._report is not None:
            records.setdefault('readiness', self._report)
        plan = self._editedPlan()
        if plan:
            records['plan'] = plan
        dialog = QDialog(self._widget)
        dialog.setObjectName('preparationDetailsDialog')
        dialog.setWindowTitle(self.tr('Preparation details'))
        dialog.setAccessibleName(self.tr('Preparation details'))
        layout = QVBoxLayout(dialog)
        pages = QTabWidget(dialog)
        pages.setObjectName('preparationDetailsTabs')
        layout.addWidget(pages)
        # DP-7051. The records as a tree a person reads first; the JSON the
        # mesher receives stays, last, with a copy button.
        from foammesh.view.widgets.record_tree import record_tree
        if records:
            summary = record_tree(_findingsFirst(records), dialog)
        else:
            summary = QLabel(self.tr('Nothing has been checked yet.'), dialog)
            summary.setAlignment(Qt.AlignmentFlag.AlignCenter)
        summary.setObjectName('preparationDetailsSummary')
        summary.setAccessibleName(self.tr('Preparation summary'))
        pages.addTab(summary, self.tr('Summary'))
        # DP-513. The identity tree is lent to the dialog and taken back,
        # so one tree is filled per report whether or not it is on screen.
        home = self._bodyTree.parentWidget()
        pages.addTab(self._bodyTree, self.tr('Bodies and patches'))
        self._bodyTree.setVisible(True)
        raw = QWidget(dialog)
        rawLayout = QVBoxLayout(raw)
        view = QTextEdit(raw)
        view.setObjectName('preparationDetailsText')
        view.setReadOnly(True)
        view.setAccessibleName(self.tr('Preparation details'))
        view.setPlainText(json.dumps(records, indent=2, sort_keys=True,
                                     default=str)
                          if records else
                          self.tr('Nothing has been checked yet.'))
        rawLayout.addWidget(view)
        copy = QPushButton(self.tr('Copy'), raw)
        copy.setObjectName('preparationDetailsCopy')
        copy.clicked.connect(lambda: QApplication.clipboard().setText(
            view.toPlainText()))
        rawLayout.addWidget(copy, 0, Qt.AlignmentFlag.AlignRight)
        pages.addTab(raw, self.tr('Raw records'))
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close,
                                   parent=dialog)
        buttons.rejected.connect(dialog.reject)
        buttons.accepted.connect(dialog.accept)
        layout.addWidget(buttons)
        dialog.resize(640, 480)

        def closed(_result):
            # The tree goes home when the dialog closes (Plan 50 IP19: opened
            # without a nested event loop).
            self._bodyTree.setParent(home)
            self._bodyTree.setVisible(False)
            dialog.deleteLater()

        openDialog(dialog, closed)

    def clearResult(self):
        """Throw away the geometry that was prepared from the old one.

        GEO-08/DP-302. This was `return`. Every other page in the shell
        answers an unlock by dropping what it computed, and this one kept
        `foammesh/geometry/prepared/current.json`, the recorded decision and
        the settled hosted task -- so a reader who unlocked the geometry to
        replace it went on meshing the geometry they had just replaced, with
        a task tree that agreed nothing had changed.
        """
        self._dropShownResult()

        def discarded(_result):
            self._updateAsIsState()
            self._updateNextStepAvailable()

        submit(app.facadeClient, 'geometry.prepared.discard', {},
               then=discarded)
        self.stepReset.emit()

    def resetForRefresh(self):
        """Redraw this page empty after a reload, keeping what was recorded.

        LIVE-V. `StepManager.load()` resets every page above the saved step
        on each reload, and `clearResult()` here throws the published
        revision and the recorded decision away. A reload follows every
        applied transaction, so a decision recorded while the saved step was
        still `1. Geometry` -- `geometry.preparation.decide` and
        `geometry.prepared.create` sent to a case that had not walked on yet
        -- was discarded again by the reload their own transactions caused,
        and `workflow.status` read `undecided` straight after both applied.
        Throwing the record away is the answer to an unlock (`clearResult`);
        a refresh only repaints, and a revision whose geometry changed stops
        being current by its fingerprint (`PreparedGeometryStore.current`).
        """
        self._dropShownResult()
        self._updateAsIsState()
        self._updateNextStepAvailable()
        self.stepReset.emit()

    def _dropShownResult(self):
        self._repairPlan = None
        self._details = {}
        self._clearPlanCards()
        self._planArea.setVisible(False)
        self._planEmpty.setText(self._planEmptyText(suggested=False))
        self._syncPlanButtons(searched=False, actions=False)
        self._repairReport.setText('')
        self._wrapPreview.setText('')
        self.clearRefusal()
        self._findings.setRowCount(0)
        self._report = None

    def _dropPlan(self):
        """DP-8102. Take the plan down with its cards and its result line, so
        that the page offers the search again."""
        self._repairPlan = None
        self._clearPlanCards()
        self._planEmpty.setText(self._planEmptyText(suggested=False))
        self._repairReport.setText('')

    def _planIsOld(self) -> bool:
        """DP-8102. Whether the plan was made for a revision that is not the
        current one: a repair, a restore or a connected program wrote another.
        """
        plan = self._repairPlan or {}
        if plan.get('base_revision') is None:
            return False
        return not any(
            item.get('geometry_id') == plan.get('geometry_id')
            and int(item.get('revision') or 1) == int(plan['base_revision'])
            for item in (self._report or {}).get('geometries', ()))

    def forgetRemovedGeometry(self):
        """Drop what this page drew from a geometry set that has changed.

        DP-1213. Removing a geometry on `1. Geometry` left this page holding
        the readiness report, the body tree and the repair plan of the set
        before it, the removed body still in them, until something else
        redrew it. Nothing here asks the facade for anything: the next
        `show()` fetches the report of the set as it now is, and the prepared
        revision of the old set is no longer current once its fingerprint
        stops matching (`PreparedGeometryStore.current`).
        """
        self._repairPlan = None
        self._details = {}
        self._clearPlanCards()
        self._planArea.setVisible(False)
        self._planEmpty.setText(self._planEmptyText(suggested=False))
        self._syncPlanButtons(searched=False, actions=False)
        self._repairReport.setText('')
        self._wrapPreview.setText('')
        self._findings.setRowCount(0)
        self._bodyTree.clear()
        self._report = None
        self._offerGeometries([])

    def _toggleSurfaceNames(self, shown):
        if self._surfaceNamesHeader.isChecked() != bool(shown):
            self._surfaceNamesHeader.setChecked(bool(shown))
        self._boundaryPanel.setVisible(shown)
        if shown:
            self._boundaryPanel.refresh()
        self._sayWrittenNames()

    def _sayWrittenNames(self) -> None:
        """DP-7892. Which names the mesh writes otherwise, while the card
        that says it is folded."""
        text = ''
        if not self._surfaceNamesHeader.isChecked():
            try:
                text = str(query(app.facadeClient, 'geometry.patches.list')
                           .payload.get('written_names') or '')
            except (AttributeError, FacadeError, OSError, RuntimeError,
                    ValueError):
                text = ''                   # the readiness line says why
        self._writtenNames.setText(text)
        self._writtenNames.setVisible(bool(text))

    def boundaryPanel(self):
        """The boundary tools (Plan 43 LY13, D2)."""
        return self._boundaryPanel

    def featureAnglePanel(self):
        """The project Feature-angle control (Plan 42 SG5)."""
        return self._featureAnglePanel

    def refresh(self):
        # C31-12. `geometry.readiness` is a READ that declares an artifact
        # (`readiness_report`), so the registry classes it as a mutation and
        # `query()` refuses it -- it has to stay on the write path. What it
        # does not have to do is hold the GUI thread while a CAD readiness
        # report is computed and written, which is the slowest thing this
        # page asks for. The report is fetched, and the redraw below happens
        # when it arrives, in the same order as before.
        self._followMesher()
        self._syncEngine()
        self._featureAnglePanel.reload()
        if self._boundaryPanel.isVisibleTo(self._widget):
            self._boundaryPanel.refresh()
        self._sayWrittenNames()
        self._askReadiness()

    def _askReadiness(self) -> None:
        if getattr(self, '_reportHolds', 0):
            self._reportOwed = True
            return

        self._readinessAsked = asked = self._readinessAsked + 1
        waiting = getattr(self, '_readinessTask', None)
        case = open_session(app.facadeClient)
        if (waiting is not None and not waiting.done()
                and case == self._readinessCase):
            # DP-8265. One report is on its way: the next one is asked for
            # when it has come, once for however many changes there were.
            self._readinessOwed = True
            return
        self._readinessOwed = False
        self._readinessCase = case

        def rendered(result):
            if closed_case.left():
                return                  # DP-8104: not of the case shown now
            if asked != self._readinessAsked:
                # DP-8114: a later one is on its way, or due now.
                if self._readinessOwed:
                    self._askReadiness()
                return
            if isinstance(result, FailedResult):
                self._readinessNote.setText(
                    self.tr('Readiness unavailable: {0}').format(result.message))
                self._findings.setRowCount(0)
                self.stepReset.emit()
                return
            self._renderReadiness(result.payload)

        self._readinessTask = submit(
            app.facadeClient, 'geometry.readiness', {}, then=rendered)
        self._checkingShown(self._readinessTask)

    async def readinessSettled(self):
        """Wait until the report the last `refresh()` asked for is drawn.

        UXA8 with Plan 42 SG8. An example is imported and walked to Mesh
        setup in one go, so its Proceed on this page comes straight after the
        page opened -- before the report of the geometry just imported had
        arrived, and the verdict was read off the report of the empty case.
        """
        import asyncio

        self._askOwedReport()
        task = getattr(self, '_readinessTask', None)
        while task is not None:
            try:
                await task
            except asyncio.CancelledError:
                return
            # `submit` hands the result to `rendered` through `call_soon`.
            await asyncio.sleep(0)
            last, task = task, self._readinessTask
            if task is last:
                return

    def _showTheWayTaken(self, geometries, state) -> None:
        """DP-8257. A project prepared with Use as-is, or wrapped, came back
        with Repair chosen and its findings as if nobody had decided. Once
        for each case opened; what a person chooses after that stands. With
        nothing to repair the two ways are one, and Repair stays. DP-8281: a
        good wrap is always ready, and is shown all the same."""
        if not self._wayUnread or not geometries:
            return
        self._wayUnread = False
        if self._choices.currentIndex() != 0:
            return
        try:
            preparation = query(app.facadeClient, 'workflow.status').payload[
                'geometry_preparation']
        except (FacadeError, KeyError, OSError, RuntimeError, ValueError):
            return
        if not preparation.get('current'):
            return
        ways = {self._wayOf(geometry) for geometry in geometries}
        if 'wrapped' in ways:
            self._choices.setCurrentIndex(1)
        elif state != 'ready' and 'repaired' not in ways:
            self._choices.setCurrentIndex(2)

    @staticmethod
    def _wayOf(geometry) -> str:
        """'wrapped' or 'repaired', whichever was done last to the revision
        that is current; a split or another facet size after it is neither."""
        held = {one.get('revision'): one
                for one in geometry.get('revisions', ())}
        one = held.pop(geometry.get('revision'), None)
        while one is not None:
            if one.get('kind') in ('wrapped', 'repaired'):
                return one['kind']
            one = held.pop(one.get('parent_revision'), None)
        return ''

    def _renderReadiness(self, report):
        """Draw the readiness report `refresh()` asked for (C31-12)."""
        self._report = report
        geometries = self._report.get('geometries', [])
        # DP-9049. A refusal about a revision that is no longer there goes.
        shown = tuple((item.get('geometry_id'), item.get('revision'))
                      for item in geometries)
        if not self._refusedOf:
            self._refusedOf = shown
        elif self._refusedOf != shown:
            self.clearRefusal()
            self._refusedOf = shown
        self._bodyTree.clear()
        for geometry in geometries:
            root = self._identifiedItem(
                self._bodyTree, geometry.get('name', 'geometry'),
                geometry['geometry_id'])
            bodies = {}
            for patch in geometry.get('patches', ()):
                if patch.get('no_faces'):
                    continue
                body_index = int(patch.get('source_ref', {}).get('body_index', 0))
                body = bodies.get(body_index)
                if body is None:
                    body = QTreeWidgetItem(root, [self.tr('Body {0}').format(body_index + 1), ''])
                    bodies[body_index] = body
                self._identifiedItem(
                    body, patch.get('name') or self.tr('Unnamed patch'),
                    patch.get('patch_uuid', ''))
            if not bodies:
                self._identifiedItem(root, self.tr('Tessellated surface'),
                                     geometry.get('patch_uuid', ''))
        self._bodyTree.expandToDepth(1)
        state = self._worstState([
            item['diagnostics']['readiness']['state'] for item in geometries])
        self._showTheWayTaken(geometries, state)
        # DP-114. One verdict used to answer for two engines that disagree
        # about what is fatal, and the banner did not say which one it meant.
        # MEASURED on `cyclone`: 54 free edges, graded `repairable`, meshed by
        # snappy and refused by Gmsh at the end of its run. The grading is
        # engine-aware now, so the banner has to name the engine it graded
        # for -- and say so when no engine has been chosen yet.
        engines = {(item['diagnostics']['readiness'] or {}).get('engine')
                   for item in geometries}
        engine = engines.pop() if len(engines) == 1 else None
        # DP-9121. A case with no geometry read as blocked for want of a
        # mesher, and as needing no repair.
        self._findingsEmpty.setText(
            self.tr('No readiness findings. Nothing here needs repairing.')
            if geometries else self.tr('Nothing has been checked yet.'))
        # DP-300/DP-220. The verdict belongs beside the findings that earned
        # it, on the Repair choice, rather than above the three choices where
        # it stood between the reader and the decision. It no longer counts
        # the geometries either: the list below is the count.
        if not geometries:
            note = self.tr('No geometry has been imported yet.')
        elif engine:
            note = self.tr('Readiness for {0}: {1}.').format(
                humanise_option(engine), humanise_option(state))
        else:
            note = self.tr(
                'Readiness: {0}. No mesher is chosen yet, so this verdict '
                'is advisory for both.').format(humanise_option(state))
        # DP-6678. A finding that says what gets the geometry through says
        # it here, beside the table, not only in its row's tooltip.
        for told in self._toldFindings() or ():
            note += ' ' + told
        if state in _JUSTIFIED_STATES:
            unlisted = self._reasonsWithoutFinding(state)
            note += f' {unlisted}.' if unlisted else ''
        self._readinessNote.setText(display_unit.in_text(note))
        # DP-78. A finding used to arrive with no geometry attached, so on a
        # two-geometry case the row carrying `dropped_facets` and `tess.weld`
        # sat beside the farfield's rows looking like a property of the case.
        findings = [(item, finding) for item in geometries
                    for finding in item['diagnostics']['findings']
                    if finding['count'] or not finding.get('evaluated', True)]
        with filling(self._findings):
            self._findings.setRowCount(len(findings))
            # DP-515. The owner column tells two geometries' rows apart; on one
            # geometry it repeats one name down the table.
            self._findings.setColumnHidden(0, len(geometries) < 2)
            self._findings.setVisible(bool(findings))
            self._findingsEmpty.setVisible(not findings)
            for row, (owner, finding) in enumerate(findings):
                evaluated = bool(finding.get('evaluated', True))
                size = finding['characteristic_size']
                # R7. A row that says `Not evaluated` also printed `0` in Count,
                # so it asserted a measurement and denied taking one in the same
                # line. A check that did not run has no count and no size; the
                # dash says that, where `0` claimed a clean result.
                values = (owner.get('name') or self.tr('geometry'),
                          humanise_option(finding['kind']),
                          '{0:,}'.format(finding['count']) if evaluated
                          else '—',
                          # DP-223. The unit travels with the number: this
                          # column holds a length in one row and a count of
                          # cells in the next, so no heading speaks for both.
                          _sizeText(size, finding.get('characteristic_unit'))
                          if evaluated and size is not None
                          else '—',
                          humanise_option(finding['severity'])
                          if evaluated
                          else self.tr('Not evaluated'),
                          ', '.join(finding.get('repairable_by', ())))
                # R77. `1728` small features on a 576-triangle surface is three
                # per triangle, and reads as nonsense until you know the check
                # counts *edges*. The check has always said so in its message --
                # "1728 surface edge(s) are smaller than twice target cell size"
                # -- and the table simply never showed it.
                explanation = display_unit.in_text(
                    finding.get('message') or '')
                for column, value in enumerate(values):
                    item = QTableWidgetItem(value)
                    item.setData(Qt.ItemDataRole.UserRole, finding.get('locations', ()))
                    if explanation:
                        item.setToolTip(explanation)
                    # DP-175. Count and Size are numbers, and numbers in a
                    # column are read by their last digit, not their first.
                    if column in _NUMERIC_FINDING_COLUMNS:
                        item.setTextAlignment(Qt.AlignmentFlag.AlignRight
                                              | Qt.AlignmentFlag.AlignVCenter)
                    self._findings.setItem(row, column, item)
            # DP-9380. A column of dashes took the room of the names.
            self._findings.setColumnHidden(3, not any(
                self._findings.item(row, 3).text() != '—'
                for row in range(len(findings))))
        self._offerGeometries(geometries)
        with QSignalBlocker(self._revisionSelect):
            self._revisionSelect.clear()
            labels = []
            for geometry in geometries:
                labels.append(
                    f"{geometry.get('name', 'geometry')} r{geometry.get('revision', 1)}")
                for revision in geometry.get('revisions', ()):
                    self._revisionSelect.addItem(
                        f"{geometry.get('name', 'geometry')} r{revision['revision']} "
                        f"({revision.get('kind', 'imported')})",
                        (geometry['geometry_id'], int(revision['revision'])))
        # B6. The strip was squeezed to `Current: pi` by a combo box that
        # had taken the whole row for itself. DP-534: the two now share the
        # row by stretch, so neither is pinned to its text's width.
        self._revisionStrip.setText(self.tr('Current: {0}').format(' — '.join(labels) or 'none'))
        self._revisionStrip.setToolTip(self._revisionStrip.text())
        # UXB9 (#36). The combo elides past ten characters; every entry, and
        # the one showing, carries its whole name, and the list opens as wide
        # as its longest name.
        widest = 0
        for position in range(self._revisionSelect.count()):
            name = self._revisionSelect.itemText(position)
            self._revisionSelect.setItemData(
                position, name, Qt.ItemDataRole.ToolTipRole)
            widest = max(widest,
                         self._revisionSelect.fontMetrics().horizontalAdvance(name))
        self._revisionSelect.view().setMinimumWidth(widest + 40)
        self._revisionSelect.setToolTip(self._revisionSelect.currentText())
        self._updateAsIsState()
        if self._planIsOld():
            self._dropPlan()
        if not self._lastSync[0]:
            # DP-8102. A repaired geometry with nothing left to repair says
            # so, where the search would stand.
            self._planEmpty.setText(self._planEmptyText(
                suggested=self._activeState() == 'ready' and any(
                    item.get('kind') == 'repaired' and item.get('geometry_id')
                    == self._activeGeometryId() for item in geometries)))
        # DP-300. The wrap estimate is a coarse voxelisation of the whole
        # surface; running it on every redraw of a page the reader may not
        # even open the Wrap choice on spent that time for nothing. It runs
        # when the reader asks for it.
        self._syncPlanButtons(searched=self._lastSync[0],
                              actions=self._lastSync[1])
        self._updateNextStepAvailable()

    def _identifiedItem(self, parent, name: str, identity: str):
        """A tree row whose identity is shown short and read in full (E8)."""
        identity = str(identity or '')
        shown = identity if len(identity) <= 12 else identity[:8] + '…'
        item = QTreeWidgetItem(parent, [name, shown])
        item.setToolTip(0, name)
        if identity:
            item.setToolTip(1, identity)
            item.setData(1, Qt.ItemDataRole.UserRole, identity)
        return item

    def _highlightFinding(self):
        manager = getattr(app.window, 'geometryManager', None) if app.window else None
        if manager is None:
            return
        row = self._findings.currentRow()
        item = self._findings.item(row, 0) if row >= 0 else None
        locations = item.data(Qt.ItemDataRole.UserRole) if item is not None else ()
        if locations:
            manager.highlightLocations(locations)
        else:
            manager.clearFindingHighlight()

    def _inspectRevision(self, _index=None):
        selection = self._revisionSelect.currentData()
        if not selection:
            return
        geometry_id, revision_number = selection
        for geometry in (self._report or {}).get('geometries', ()):
            if geometry.get('geometry_id') != geometry_id:
                continue
            revision = next((item for item in geometry.get('revisions', ())
                             if int(item['revision']) == int(revision_number)), None)
            if revision is None:
                return
            report = revision.get('report')
            self._detail('revision', report if report is not None else {
                'revision': revision_number,
                'kind': revision.get('kind', 'imported'),
                'provenance': revision.get('provenance', {}),
                'report': None,
            })
            # DP-300. The page used to print the whole revision record here as
            # indented JSON, which is a file, not a setting. The record is
            # kept and shown on request; the page says which revision it is
            # holding.
            self._repairReport.setText(self.tr(
                'Revision {0} ({1}) selected. Details… shows what it '
                'recorded.').format(revision_number,
                                    revision.get('kind', 'imported')))
            return

    def _offerGeometries(self, geometries):
        """List the geometries the buttons can act on, worst state first.

        DP-78. The list opens on the geometry in the worst readiness state
        rather than the first imported, because the banner above is already
        reporting that state and the user reads the two together. A selection
        the user has picked from this list survives a refresh; one the page
        made for itself does not, and neither does a geometry that has gone
        away.
        """
        # DP-80, MEASURED. Reading the combo back to find "the choice" keeps
        # a choice nobody made: the page refreshes while the import is still
        # running, so on `drone_quadcopter` the first report holds only the
        # farfield, the combo lands on it for want of anything else, and when
        # the drone body arrives `repairable` the farfield is still current
        # and looks chosen. Only a selection that came through
        # `_geometryChosen` -- which the signal blocker below reserves for the
        # user -- outranks the worst readiness state.
        chosen = self._geometrySelect.currentData() if self._geometryPinned else None
        order = {state: rank for rank, state in enumerate(self._STATE_ORDER)}

        def severity(item):
            state = (item.get('diagnostics', {}).get('readiness') or {}).get(
                'state', 'ready')
            return -order.get(state, 0)

        with QSignalBlocker(self._geometrySelect):
            self._geometrySelect.clear()
            for item in geometries:
                readiness = (item.get('diagnostics', {}).get('readiness')
                             or {}).get('state', 'ready')
                self._geometrySelect.addItem(
                    '{0} — {1}'.format(
                        item.get('name') or self.tr('geometry'),
                        readiness.replace('_', ' ')),
                    item['geometry_id'])
            index = self._geometrySelect.findData(chosen)
            if index < 0:
                # The geometry the user pinned is no longer imported, so the
                # pin goes with it rather than transferring to whatever the
                # page picks next.
                self._geometryPinned = False
                worst = min(geometries, key=severity, default=None)
                index = (self._geometrySelect.findData(worst['geometry_id'])
                         if worst else -1)
            self._geometrySelect.setCurrentIndex(max(index, 0))
        # More than one geometry is the whole reason this control exists; on
        # a single-geometry case it would only be a line that never changes.
        visible = len(geometries) > 1
        self._geometrySelect.setVisible(visible)
        self._geometryLabel.setVisible(visible)
        # DP-300. The row itself carries the spacing, so hiding only the two
        # controls inside it would leave a band of empty page above the
        # choices. It starts hidden and appears with its contents.
        self._chooserRow.setVisible(visible)

    def _geometryChosen(self):
        """Drop a plan built for a geometry the buttons no longer act on."""
        self._geometryPinned = True
        self._repairPlan = None
        self._clearPlanCards()
        self._planEmpty.setText(self._planEmptyText(suggested=False))
        self._syncPlanButtons(searched=False, actions=False)
        self._suggestRepair()

    def _activeGeometryId(self):
        """The geometry every button on this page acts on (DP-78)."""
        chosen = self._geometrySelect.currentData()
        if chosen:
            return chosen
        geometries = (self._report or {}).get('geometries', [])
        return geometries[0]['geometry_id'] if geometries else None

    def _clearPlanCards(self):
        """Take down the cards a previous search put up."""
        self._planActions = []
        while self._planLayout.count():
            item = self._planLayout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.setParent(None)
                widget.deleteLater()
        self._planArea.setVisible(False)
        self._syncPlanButtons(searched=False, actions=False)

    def _activeState(self) -> str:
        """The readiness state of the geometry the buttons act on."""
        geometry_id = self._activeGeometryId()
        for item in (self._report or {}).get('geometries', ()):
            if item.get('geometry_id') == geometry_id:
                return ((item.get('diagnostics', {}).get('readiness') or {})
                        .get('state', 'ready'))
        return ''

    def _syncPlanButtons(self, *, searched: bool, actions: bool):
        """Show the presses that act in the plan's state, and no others.

        DP-521. Before a search only `Find repair actions` does anything new
        (Preview and Apply would run the same search first). With a plan on
        screen, Preview is the dry run and Apply writes it; Find has done.
        After a search that found nothing, none of the three has work, and
        the one-line note says where the way on is.
        """
        # UXB9 (#36). A Ready geometry has nothing to find; the button that
        # searches for repairs is not offered on it.
        self._lastSync = (searched, actions)
        self._findButton.setVisible(
            not searched and self._activeState() != 'ready')
        self._previewButton.setVisible(actions)
        self._applyButton.setVisible(actions)
        self._planEmpty.setVisible(
            bool(self._planEmpty.text()) and not actions)

    def _parameterEditor(self, parent, value, name=''):
        """A typed control for one repair parameter, and how to read it back.

        PREP-03. Every parameter used to live in one cell of raw JSON that
        the reader was expected to retype without a schema, a range or a
        unit, and a stray brace failed the whole plan. The suggestion says
        what each value is; the editor follows the value.
        """
        if isinstance(value, bool):
            control = QCheckBox(parent)
            control.setChecked(value)
            return control, control.isChecked
        if isinstance(value, int):
            control = CompactSpinBox(parent)
            control.setRange(-1_000_000_000, 1_000_000_000)
            control.setValue(value)
            return control, control.value
        if name in _LENGTH_PARAMETERS and isinstance(value, (int, float)) \
                and not isinstance(value, bool):
            # DP-7926. In the project's unit; the plan carries metres.
            control = ModelLengthBox(parent)
            control.setModelValue(value)
            return control, control.modelValue
        if isinstance(value, float):
            # DP-7246: the box holds the suggested value whole and shows a
            # tolerance of a millimetre part (4e-9 m) as it is, not as 0.
            control = CompactDoubleSpinBox(parent)
            control.setDecimals(9)
            control.setRange(-1e12, 1e12)
            control.setValue(value)
            return control, control.value
        if isinstance(value, str):
            control = QLineEdit(value, parent)
            return control, control.text
        # Lists and mappings have no editor of their own; they keep the
        # spelling the suggestion gave them and are read back as written.
        control = QLineEdit(json.dumps(value, sort_keys=True), parent)
        return control, lambda: json.loads(control.text() or 'null')

    def _scopeText(self, action):
        targets = [str(name) for name in (action.get('targets') or ())]
        return (self.tr('Acts on {0}.').format(', '.join(targets)) if targets
                else self.tr('Acts on the whole geometry.'))

    def _planCommon(self, actions):
        """What every card would say alike, said once above them (DP-515).

        MA-08, MEASURED on G3: the CAD route suggests seven actions and
        every card repeated `Acts on the whole geometry.` and
        `4 — CAD healing`, and three of them carried the same tolerance in
        three editors. What all the cards share is a heading; a value two
        or more cards share is one editor that sets all of them; the
        re-triangulation settings go under `Advanced`.
        """
        if len(actions) < 2:
            return None, None, {}
        scopes = {self._scopeText(action) for action in actions}
        bands = {_riskLabel(action['action']) for action in actions}
        scope = scopes.pop() if len(scopes) == 1 else None
        band = bands.pop() if len(bands) == 1 else None
        seen = {}
        for action in actions:
            for name, value in (action.get('params') or {}).items():
                if name in _SPECIALIST_PARAMETERS:
                    continue
                seen.setdefault(name, []).append((action['action'], value))
        shared = {}
        for name, uses in seen.items():
            values = {json.dumps(value, sort_keys=True) for _a, value in uses}
            if len(uses) > 1 and len(values) == 1:
                shared[name] = (uses[0][1], [a for a, _v in uses])
        return scope, band, shared

    def _planHeading(self, actions, scope, band, shared):
        """The one heading above the cards, and the shared editors.

        DP-219. The block is a container, not a label: its words are the
        sentence in `geometryRepairPlanScope`, which the plan computes, so it
        is named a header and stays in body type, not the page-heading type.
        """
        heading = QWidget(self._planArea)
        heading.setObjectName('geometryRepairPlanHeader')
        box = QVBoxLayout(heading)
        box.setContentsMargins(0, 0, 0, 0)
        words = ' '.join(part for part in (
            scope, self.tr('Risk band {0}.').format(band) if band else '')
            if part)
        readers = {}
        if words:
            label = QLabel(words, heading)
            label.setObjectName('geometryRepairPlanScope')
            label.setWordWrap(True)
            if band:
                label.setToolTip(_riskDetail(actions[0]['action']))
            box.addWidget(label)
        if shared:
            form = SheetForm()
            form.setContentsMargins(0, 0, 0, 0)
            for name in sorted(shared):
                value, users = shared[name]
                control, read = self._parameterEditor(heading, value, name)
                control.setToolTip(self.tr('Used by: {0}').format(
                    ', '.join(_actionName(user) for user in users)))
                form.addRow(_parameterLabel(name), _withUnit(control))
                readers[name] = read
            box.addLayout(form)
        return heading, readers

    def _planAdvanced(self, specialist):
        """The re-triangulation settings, under one `Advanced` fold."""
        header = FolderHeader(self.tr('Advanced'), self._planArea)
        header.setObjectName('geometryRepairPlanAdvanced')
        header.setAccessibleName(self.tr('Advanced repair settings'))
        body = QWidget(self._planArea)
        form = SheetForm(body)
        form.setContentsMargins(0, 0, 0, 0)
        readers = {}
        for action, name, value in specialist:
            control, read = self._parameterEditor(body, value, name)
            control.setToolTip(_actionName(action))
            form.addRow(_parameterLabel(name), _withUnit(control))
            readers[(action, name)] = read
        header.setContents(body)
        return header, body, readers

    def _planCard(self, action, *, scope=True, band=True, shared=None,
                  specialist=None):
        """One suggested repair: what it does, where, and on what settings."""
        card = QWidget(self._planArea)
        card.setObjectName('geometryRepairAction')
        box = QVBoxLayout(card)
        # DP-195. One card is held off the next by the spacing the plan
        # area already carries, not by a distance typed in here.
        box.setContentsMargins(0, 0, 0, 0)
        heading = QHBoxLayout()
        use = QCheckBox(_actionName(action['action']), card)
        use.setChecked(bool(action.get('enabled', True)))
        # DP-186. The checkbox is spoken by the words beside it. What the
        # band means, and which operation this is, are said in the
        # description and the tooltip rather than in a second name.
        use.setAccessibleDescription(self.tr(
            'Include this repair when the plan is previewed or applied.'))
        use.setToolTip(_riskDetail(action['action']))
        heading.addWidget(use, 1)
        if band:
            label = QLabel(_riskLabel(action['action']), card)
            label.setToolTip(_riskDetail(action['action']))
            heading.addWidget(label)
        box.addLayout(heading)
        if scope:
            surfaces = QLabel(self._scopeText(action), card)
            surfaces.setWordWrap(True)
            box.addWidget(surfaces)
        editors = {}
        shared = shared or {}
        parameters = dict(action.get('params') or {})
        own = []
        for name in sorted(parameters):
            if name in shared:
                editors[name] = shared[name]
            elif name in _SPECIALIST_PARAMETERS and specialist is not None:
                specialist.append((action['action'], name, parameters[name]))
            else:
                own.append(name)
        if own:
            form = SheetForm()
            form.setContentsMargins(0, 0, 0, 0)
            for name in own:
                control, read = self._parameterEditor(card, parameters[name],
                                                      name)
                form.addRow(_parameterLabel(name), _withUnit(control))
                editors[name] = read
            box.addLayout(form)
        return card, {'action': action['action'], 'use': use,
                      'editors': editors, 'params': parameters}

    def _suggestRepair(self):
        """Search the findings for repairs this geometry can run (PREP-03)."""
        geometry_id = self._activeGeometryId()
        if not geometry_id:
            return
        self._repairPlan = query(
            app.facadeClient, 'geometry.repair.suggest',
            {'geometry_id': geometry_id}).payload
        actions = list(self._repairPlan.get('actions', ()))
        self._clearPlanCards()
        scope, band, shared = self._planCommon(actions)
        readers = {}
        if scope or band or shared:
            heading, readers = self._planHeading(actions, scope, band, shared)
            self._planLayout.addWidget(heading)
        specialist = []
        for action in actions:
            card, entry = self._planCard(
                action, scope=scope is None, band=band is None,
                shared=readers, specialist=specialist)
            self._planLayout.addWidget(card)
            self._planActions.append(entry)
        if specialist:
            header, body, advanced = self._planAdvanced(specialist)
            self._planLayout.addWidget(header)
            self._planLayout.addWidget(body)
            for entry in self._planActions:
                for (owner, name), read in advanced.items():
                    if owner == entry['action']:
                        entry['editors'][name] = read
        self._planArea.setVisible(bool(actions))
        # R11. The note is about what the page is waiting for, so it has to
        # change once the wait is over -- otherwise it still asks for the
        # search directly above that search's own answer.
        self._planEmpty.setText(self._planEmptyText(suggested=True))
        # DP-514/DP-521. The plan is on screen, and Preview and Apply act
        # on it; with no plan, the note is the whole answer, said once (the
        # result line used to repeat it as `No repair needed.`).
        self._syncPlanButtons(searched=True, actions=bool(actions))
        self._repairReport.setText(
            self.tr('{0} found.').format(
                count_text(len(actions), 'repair action'))
            if actions else '')
        self._labelWatcher.run()

    def _editedPlan(self):
        if not self._repairPlan:
            self._suggestRepair()
        plan = dict(self._repairPlan or {})
        actions = []
        for entry in self._planActions:
            params = dict(entry['params'])
            for name, read in entry['editors'].items():
                params[name] = read()
            actions.append({'action': entry['action'], 'params': params,
                            'enabled': entry['use'].isChecked()})
        plan['actions'] = actions
        return plan

    @qasync.asyncSlot()
    async def _previewRepair(self):
        return await self._previewRepairCore()

    async def _previewRepairCore(self):
        self.clearRefusal()
        try:
            plan = self._editedPlan()
            preview = (await self._runPreparation(
                'geometry.repair.preview', {'plan': plan})).payload
        except (TypeError, ValueError) as error:
            await modal(messages.warning,
                        self._widget, self.tr('Repair plan'), str(error))
            return None
        except (FacadeError, OSError) as error:
            self._sayRepairRefused(
                self.tr('The repairs were not previewed: {0}'), error)
            return None
        self._repairPlan = plan
        self._repairPlan['expected_preview_digest'] = preview.get('preview_digest')
        # DP-89. A preview that will not render is still a preview: the
        # apply path downstream reads its entries, not this line. Report the
        # render failure here instead of raising out of the slot, which
        # killed the whole repair action and left the page looking idle.
        #
        # DP-300/PREP-03. One line of it is on the page; the document itself
        # is on `Details`, which is where a reader who wants the digest and
        # the per-action entries goes.
        whole = self._detail('preview', preview)
        _writes, effect = repair_effect_text(preview)
        self._repairReport.setText(' '.join(filter(None, (self.tr(
            '{0} previewed.').format(
            count_text(len(preview.get('entries') or ()), 'repair action')),
            effect)))
            if whole else self.tr(
                '{0} previewed. Part of what it reported could not be shown; '
                'Details… has the rest. The repair itself is '
                'unaffected.').format(count_text(
                    len(preview.get('entries') or ()), 'repair action')))
        return preview

    def _sayRepairRefused(self, sentence, error):
        """DP-8102. Say why a preview or a repair was refused. A plan of an
        earlier revision can never run, so it goes."""
        if _isStale(error):
            self._dropPlan()
            self.refresh()
            self.showProceedRefusal(self.tr(
                'The geometry changed after these repairs were found, so '
                'nothing was written. Look for repairs again.'))
            return
        self._sayNotDone(error, sentence, _errorDetail)

    @qasync.asyncSlot()
    async def _applyRepairPlan(self):
        """Preview, write the plan as a new revision, and move on (DP-301)."""
        self.clearRefusal()
        self._justWrapped = False
        preview = await self._previewRepairCore()
        if not preview:
            return
        if not preview.get('entries'):
            self.showProceedRefusal(self.tr(
                'No repair ran, so nothing was written. Nothing in the '
                'findings maps to a repair this geometry can run.'))
            return
        # DP-487. An action that changed nothing is said to have changed
        # nothing, and a plan in which every action did is not offered as a
        # revision to create.
        writes, effect = repair_effect_text(preview)
        if not writes:
            self.showProceedRefusal(effect)
            return
        answer = await messages.questionAsync(
            self._widget, self.tr('Apply repair preview'),
            ' '.join(filter(None, (
                self.tr('{0} previewed.').format(
                    count_text(len(preview['entries']), 'repair action')),
                effect, self.tr('Create a new geometry revision?')))),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel)
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            await self._runPreparation('geometry.repair.apply',
                                       {'plan': self._repairPlan})
        except (FacadeError, OSError, RuntimeError, ValueError) as error:
            self._sayRepairRefused(
                self.tr('The repairs were not written: {0}'), error)
            return
        # DP-8102. The plan was for the revision before this one.
        self._dropPlan()
        self._repairReport.setText(' '.join(filter(None, (
            self.tr('{0} applied.').format(
                count_text(len(preview['entries']), 'repair action')),
            effect))))
        self._justRepaired = True
        self.refresh()
        # What Proceed may do is read off the report of the new revision.
        await self.readinessSettled()
        # DP-301. The same route the footer takes: preparing the geometry is
        # what this step is for, so the press that prepares it finishes it.
        self.proceedRequested.emit()

    def _wrapParameters(self):
        parameters = {**self._wrapSizingParameters(),
                      'smoothing_strength': self._wrapSmoothing.value(),
                      'minimum_component_size': self._wrapMinComponent.value(),
                      'mode': self._wrapMode.currentData()}
        if self._wrapGap.value() > 0:
            parameters['max_gap'] = self._metres(self._wrapGap)
        if self._wrapDeviation.value() > 0:
            parameters['max_deviation'] = self._metres(self._wrapDeviation)
        try:
            seeds = self._wrapSeeds.modelPoints()
        except ValueError:                       # something typed is no number
            seeds = [()]
        if any(len(point) != 3 for point in seeds):
            raise ValueError(self.tr('Each fluid seed must contain x, y and z.'))
        if seeds:
            parameters['fluid_seeds'] = seeds
        return parameters

    @qasync.asyncSlot()
    async def _estimateWrap(self):
        return await self._estimateWrapCore()

    async def _estimateWrapCore(self):
        geometry_id = self._activeGeometryId()
        if not geometry_id:
            return None
        try:
            parameters = self._wrapParameters()
        except ValueError as error:
            await modal(messages.warning,
                        self._widget, self.tr('Wrap controls'), str(error))
            return None
        try:
            preview = (await self._runPreparation(
                'geometry.wrap.preview',
                {'geometry_id': geometry_id, **parameters})).payload
        except (FacadeError, OSError, RuntimeError, ValueError) as error:
            # DP-7093. A refused wrap says so, where the press was.
            # DP-8232. On one line: the read-out said it a second time.
            self._wrapPreview.setText('')
            self._sayNotDone(error, '{0}', wrapRefusalText)
            return None
        # DP-7718. The refusal of the try before stood beside a good preview.
        self.clearRefusal()
        self._wrapPreview.setText(self._wrapPreviewText(preview))
        return preview

    def _wrapPreviewText(self, preview):
        coarse = preview.get('coarse_preview', {})
        text = self.tr(
            'Grid {0} × {1} × {2}; memory {3:.1f} MiB; '
            'coarse preview {4:,} cells').format(
                *preview['dimensions'], preview['memory_bytes'] / 1024 ** 2,
                coarse.get('cells', 0))
        if coarse.get('same_as_apply') is False:
            # DP-640. The preview grid is capped; say so rather than let a
            # coarse result stand for the wrap that will be written.
            text += self.tr(
                ' (previewed on a {0}-cell grid; applied on {1})').format(
                    coarse.get('resolution'), coarse.get('applied_resolution'))
        volume = wrapVolumeText(coarse.get('volume'))
        return '\n'.join((text, *((volume,) if volume else ()), *map(display_unit.in_text,
                                     coarse.get('warnings', ()))))

    @qasync.asyncSlot()
    async def _applyWrap(self):
        """Wrap the geometry, and move on once it is wrapped (DP-301)."""
        self.clearRefusal()
        geometry_id = self._activeGeometryId()
        preview = await self._estimateWrapCore()
        if not geometry_id or preview is None:
            return
        answer = await messages.askAsync(
            QMessageBox.Icon.Warning,
            self._widget, self.tr('Apply wrap'),
            self._wrapAcceptanceSummary(preview),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel)
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            await self._runPreparation(
                'geometry.wrap.apply', {'geometry_id': geometry_id,
                                        **self._wrapParameters()})
        except (FacadeError, OSError, RuntimeError, ValueError) as error:
            self._sayNotDone(error, self.tr(
                'The wrap was not written: {0}'), wrapRefusalText)
            return
        self.refresh()
        # DP-9254. Proceed is read off the report of the wrap, not of the
        # surface before it.
        await self.readinessSettled()
        # The proceed slot is asynchronous: the flag has to outlive the emit
        # and is cleared by the next repair or as-is press.
        self._justWrapped, self._justRepaired = True, False
        self.proceedRequested.emit()

    def _wrapAcceptanceSummary(self, preview):
        coarse = preview['coarse_preview']
        transfer = coarse['patch_transfer']
        recovery = transfer.get('per_patch_recovery_fraction', {})
        # DP-8051. The names of the surface list, one row for each surface,
        # which can be made of more than one face.
        names = coarse.get('patch_names') or {}
        kept: dict = {}
        for face in sorted(recovery, key=lambda each: (len(each), each)):
            row = kept.setdefault(
                names.get(face) or self.tr('Patch {0}').format(face), [0., 0.])
            whole = transfer.get('source_patch_area', {}).get(face, 1.0)
            row[0] += recovery[face] * whole
            row[1] += whole
        patch_rows = '\n'.join(
            self.tr('  {0}: {1:.1%} area recovered').format(
                name, area / max(whole, 1e-30))
            for name, (area, whole) in kept.items())
        if not patch_rows:
            patch_rows = self.tr('  No named source patches were available.')
        grid = ''
        if coarse.get('same_as_apply') is False:
            # DP-640. The acceptance numbers come from the capped grid.
            grid = self.tr(
                '  This preview was meshed on a {0}-cell grid; the wrap is '
                'applied on a {1}-cell grid, so its triangles, deviation and '
                'patch recovery will differ.\n').format(
                    coarse.get('resolution'), coarse.get('applied_resolution'))
        budget = float(coarse.get('deviation_budget') or 0.0)
        over = ''
        if budget and coarse['deviation']['max'] > budget \
                and _sizeText(coarse['deviation']['max'], 'm') \
                != _sizeText(budget, 'm'):                     # DP-9253
            # DP-8051. 16.5 mm stood beside a budget of 7.143 mm, unsaid.
            over = self.tr(
                '  The maximum deviation is over the budget: part of the wrap '
                'lies farther than that from your surface, as at sharp edges '
                'or over a closed gap. The wrap is written all the same. To '
                'have it refused, set Maximum deviation first.\n')
        warnings = ''.join(f'{each}\n\n' for each in coarse.get('warnings', ()))
        volume = wrapVolumeText(coarse.get('volume'))
        volume = f'  {volume}\n' if volume else ''
        return warnings + self.tr(
            'Wrapping changes geometry.\n\n'
            'Coarse acceptance preview:\n'
            '{7}'
            '  Watertight: {0}\n'
            '  Triangles: {1:,}\n'
            '  Maximum deviation: {2} (budget {3})\n'
            '{8}'
            '{9}'
            '  Unassigned patch area: {4:.1%}\n'
            '  New-skin fraction: {5:.1%}\n'
            'Patch transfer:\n{6}\n\n'
            'The imported revision remains immutable. Continue?').format(
                coarse['watertight'],
                coarse.get('triangle_count', coarse.get('cells', 0)),
                _sizeText(coarse['deviation']['max'], 'm'),
                _sizeText(coarse.get('deviation_budget', 0.0), 'm'),
                transfer.get('unassigned_area_fraction',
                             transfer.get('unassigned_fraction', 1.0)),
                coarse['new_skin_fraction'],
                patch_rows, grid, over, volume)

    def _restoreRevision(self):
        selection = self._revisionSelect.currentData()
        if not selection:
            return
        geometry_id, revision = selection
        def rolledBack(result):
            self.refresh()
            if isinstance(result, FailedResult):            # DP-7925
                self.showProceedRefusal(self.tr(
                    'The revision was not restored: {0}').format(
                        result.message))

        def answered(answer):
            if answer == QMessageBox.StandardButton.Yes:
                # C31-12. The rollback is scheduled and the redraw is its
                # continuation, so the page is redrawn after the rollback, as
                # before -- not on the GUI thread while it runs.
                submit(app.facadeClient, 'geometry.repair.rollback', {
                    'geometry_id': geometry_id, 'target_revision': revision},
                    then=rolledBack)

        messages.askQuestion(
            self._widget, self.tr('Restore geometry revision'),
            self.tr('Make revision {0} current? Existing revisions are retained.').format(revision),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel, then=answered)

    def _recordAsIs(self):
        self._justWrapped = self._justRepaired = False
        # DP-126. Defence in depth for the disabled button: the facade
        # refuses this outright (DP-125), and asking for a justification it
        # will throw away is worse than saying so here.
        fatal, engine = self._engineFatal()
        if fatal:
            messages.warning(
                self._widget, self.tr('Geometry preparation'),
                self.tr('This geometry cannot be meshed by {0} as it is: '
                        '{1}. Repair or wrap it, or choose the other '
                        'mesher.').format(
                            humanise_option(engine) if engine
                            else self.tr('the chosen mesher'),
                            ', '.join(kind.replace('_', ' ')
                                      for kind in fatal)))
            return
        state = self._worstState([
            item['diagnostics']['readiness']['state']
            for item in (self._report or {}).get('geometries', [])])
        if state not in _JUSTIFIED_STATES:
            # DP-301. Nothing here needs a written reason, so this press is
            # the whole decision -- and the shell already knows how to turn a
            # decision into a prepared revision, a settled task and the next
            # open row. Asking for that route is how the page control and the
            # footer stay one route rather than two.
            self.proceedRequested.emit()
            return
        # R197. This asks for a justification a reviewer reads later
        # and offered a single-line box to write it in. Same prompt,
        # same dialog as the quality gate's `Accept anyway`.
        # Plan 50 IP19: the reason arrives once the dialog closes.
        JustificationDialog.ask(
            self._widget, self.tr('Acknowledge geometry risk'),
            self.tr('Explain why this geometry should be used without '
                    'preparation. This is recorded against the case.'),
            then=self._recordAsIsWithReason)

    def _recordAsIsWithReason(self, reason):
        if not reason:
            return
        parameters = {'decision': 'as_is', 'ack_reason': reason}

        # C31-12. Decide, then freeze, then redraw -- the same three steps in
        # the same order, each one starting when the one before it answered.
        # A refusal used to leave the exception to whatever called the slot,
        # which showed the user nothing; it is now named where it happened.
        def decided(result):
            if isinstance(result, FailedResult):
                self.showProceedRefusal(self.tr(
                    'The decision was not recorded: {0}').format(
                        result.message))
                return
            self._freezePreparedGeometry({'decision': parameters['decision'],
                                          'ack_reason': reason},
                                         then=self._asIsRecorded)

        submit(app.facadeClient, 'geometry.preparation.decide', parameters,
               then=decided)

    def _asIsRecorded(self):
        """Redraw, then take the route the footer takes (DP-301)."""
        if closed_case.left():
            return                                              # DP-8104
        self.refresh()
        self.proceedRequested.emit()

    # -- saying why the page did not move (DP-301) --------------------------- #

    def _messageLabels(self):
        """The refusal line of each choice, in the order the tabs stand."""
        return (self._repairMessage, self._wrapMessage, self._asIsMessage)

    def clearRefusal(self):
        """Take down whatever the last refused press left on screen."""
        for label in self._messageLabels():
            label.setText('')
            label.setVisible(False)

    def _sayNotDone(self, error, sentence, words) -> None:
        """Say that a repair or a wrap gave nothing: *sentence* with what
        *words* makes of *error*, or that it was cancelled (DP-8113)."""
        if was_cancelled(error):
            self._repairReport.setText('')      # "Cancellation: Requested"
            self.showProceedRefusal(str(error), 'info')
        else:
            self.showProceedRefusal(sentence.format(words(error)))

    def showProceedRefusal(self, text, status='error'):
        """Say why nothing moved, beside the control that was pressed.

        DP-301. The footer says it in the status bar, which is where the
        footer is. A control halfway up the page is not, and a sentence that
        appears for ten seconds at the bottom of the window is not an answer
        to a press that happened somewhere else.
        """
        if closed_case.silenced(text):                          # DP-8104
            return
        self.clearRefusal()
        labels = self._messageLabels()
        index = self._choices.currentIndex()
        label = labels[index] if 0 <= index < len(labels) else labels[0]
        if text == self._preparingCancelled():
            status = 'info'
        if label.property('foammeshStatus') != status:
            label.setProperty('foammeshStatus', status)
            label.style().unpolish(label)
            label.style().polish(label)
        label.setText(display_unit.in_text(text))
        label.setVisible(True)
        # DP-9049. What the geometry was when this was said.
        self._refusedOf = self._shownRevisions()
        # DP-9166. It can stand below the part of the sheet in sight.
        QTimer.singleShot(0, label, lambda: _bringIntoSight(label))

    def _shownRevisions(self):
        """The geometries and revisions of the report on the page, or None
        while the next one is on its way."""
        task = getattr(self, '_readinessTask', None)
        if task is not None and not task.done():
            return None
        if self._report is None:           # dropped by a reload (DP-7870)
            return None
        return tuple((item.get('geometry_id'), item.get('revision'))
                     for item in (self._report or {}).get('geometries', ())) \
            or None

    def _freezePreparedGeometry(self, preparation, then=None):
        """Materialize the prepared geometry the meshers actually consume.

        Recording the decision only writes it into the configuration. The
        engines read ``PreparedGeometryStore.current()``, so without this the
        decision was accepted and the Gmsh run then refused with "prepare the
        geometry before running Gmsh" -- a step the GUI offered no way to take.

        C31-12: scheduled, not blocking. ``then`` runs afterwards either way,
        because the decision itself stands whether or not the freeze did.
        """
        def frozen(result):
            if (isinstance(result, FailedResult)
                    and not self._meshedFromPrepared(result.error)):
                error = result.error
                if was_cancelled(error):
                    # DP-8113. Going on would prepare it again.
                    self.refresh()
                    self.showProceedRefusal(self._preparingCancelled())
                    return
                detail = (getattr(error, 'details', None) or {}).get(
                    'error', str(error))
                messages.warning(
                    self._widget, self.tr('Geometry preparation'),
                    self.tr('The decision was recorded, but the prepared geometry '
                            'could not be frozen: {0}').format(detail))
            if then is not None:
                then()

        submit(app.facadeClient, 'geometry.prepared.create',
               {'preparation': preparation}, then=frozen)

    @staticmethod
    def _worstState(states):
        order = GeometryRepairPage._STATE_ORDER
        return max(states, key=order.index) if states else 'blocked'


#: DP-522. The re-triangulation settings, named with their units. The
#: generic spelling gave `Linear deflection` with no unit at all -- on a
#: panel whose own number had been applied in millimetres (DP-520) -- and
#: `Angular deflection deg`, the parameter's suffix read out as a word.
_PARAMETER_LABELS = {
    'linear_deflection': 'Linear deflection',
    'angular_deflection_deg': 'Angular deflection (°)',
}

#: The repair parameters that are lengths. The plan and the healing backend
#: carry them in metres (DP-530); the box shows the project's unit, and the
#: unit stands beside it (DP-7926).
_LENGTH_PARAMETERS = frozenset({'linear_deflection', 'tolerance',
                                'max_hole_size', 'hole_size'})


def _bringIntoSight(label):
    """DP-9166. Scroll the sheet that holds *label* so that it can be read."""
    parent = label.parentWidget()
    while parent is not None and not isinstance(parent, QScrollArea):
        parent = parent.parentWidget()
    if parent is None or parent.widget() is None:
        return
    if parent.widget().layout() is not None:
        parent.widget().layout().activate()
    parent.ensureWidgetVisible(label)


def _withUnit(control):
    """A length's box with its unit beside it; any other editor as it is."""
    return length_cell(control) if isinstance(control, ModelLengthBox) \
        else control


def _parameterLabel(name: str) -> str:
    """The label a repair parameter's editor stands beside."""
    label = _PARAMETER_LABELS.get(name)
    if label is None:
        return humanise_option(name)
    return QCoreApplication.translate('GeometryRepairPage', label)


def _riskLabel(action: str) -> str:
    """Which risk band an action belongs to, in the words the page shows.

    Plan 26 WP7.4. Grouping repair actions by risk lets a user tell what is
    safe to apply blindly from what moves geometry. CAD healing ids are not in
    the tessellated catalogue at all -- they apply before tessellation, which
    is band 4 -- so they are named here rather than looked up.
    """
    band = _riskBand(action)
    return f'{band} — {REPAIR_BANDS[band][0]}' if band in REPAIR_BANDS else '-'


def _riskDetail(action: str) -> str:
    band = _riskBand(action)
    return REPAIR_BANDS[band][1] if band in REPAIR_BANDS else ''


def _riskBand(action: str) -> int:
    if str(action).startswith('cad.'):
        return 4
    spec = TESSELLATED_ACTIONS.get(action)
    return spec.band if spec is not None else -1
