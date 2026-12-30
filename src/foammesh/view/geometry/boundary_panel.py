#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""Naming the boundaries the solver will see, on the page that owns them.

R178. These controls were built as a fourth tab on **2. Repair**, beside
Repair, Wrap and Use as-is, because that page already owned the other views
onto the geometry artifact. Nothing made them belong there: `geometry.patches.*`
reads the artifact store directly and needs no repair, no wrap and no prepared
revision. Meanwhile the boundaries themselves are rows in the geometry tree
(R169), so a user who split a surface saw the five new boundaries under
**1. Geometry** and had to go forward a step to name them -- and a user who
never opened Repair, because the geometry was clean, never found the controls
at all.

DP-B1. Mounting the panel here left the page carrying two lists of the same
seven boundaries: the tree, which showed them, and this table, which edited
them. The four operations are the part worth keeping, so they are extracted
into `BoundaryOperations` and driven from the tree's own selection by
`BoundaryActions`. `BoundaryPanel` stays for the Repair page, which mounts it
beside its other views onto the same artifact.
"""
from __future__ import annotations

from PySide6.QtCore import Qt, Signal, QSignalBlocker
from PySide6.QtGui import QAction
from PySide6.QtWidgets import (QAbstractItemView, QDialog,
                               QDialogButtonBox, QFormLayout, QHBoxLayout,
                               QHeaderView, QInputDialog, QLabel,
                               QMessageBox, QPushButton, QSizePolicy,
                               QTableWidget,
                               QTableWidgetItem, QToolButton, QVBoxLayout,
                               QWidget)

from foammesh.core import display_unit
from foammesh.app import app
from foammesh.core.facade.errors import FacadeError
from foammesh.core.geometry.features.manifest import DEFAULT_FEATURE_ANGLE_DEG
from foammesh.core.geometry.surface_uses import MERGE, SPLIT, what_happens
from foammesh.db.configurations_schema import GeometryType
from foammesh.view import closed_case
from foammesh.view.facade_client import FailedResult, query, submit
from foammesh.view.geometry.rename_many_dialog import RenameManyDialog
from foammesh.view.geometry.feature_angle_panel import (project_feature_angle,
                                                     seed_from_project)
from foammesh.view.theming.metrics import CompactDoubleSpinBox, UnitLabel, unit_cell
from foammesh.view.configuration_read import configuration_view
from foammesh.view.widgets.limited_inputs import LimitedNumber
from foammesh.view.widgets.info_hint import InfoHint, with_hint
from widgets.fit_to_text import FlowLayout, fit_to_text
from widgets import async_dialog as dialogs
from widgets import async_message_box as messages

# DP-185. One sentence per control, written once: the action row and the
# repair page panel offer the same two controls and say the same thing.
SPLIT_BY_ANGLE_TOOLTIP = (
    'Cut the surface into one boundary per smooth region. Writes a '
    'new geometry revision; the previous one stays recoverable.')
FEATURE_ANGLE_TOOLTIP = (
    'Two triangles stay on one boundary while their normals differ '
    'by less than this')
# DP-511. The note under the geometry list is one line; the reason it is
# given is the tooltip, so the line does not wrap into a paragraph.
SINGLE_BOUNDARY_NOTE = 'One boundary only: split by angle to add inlets.'
SINGLE_BOUNDARY_DETAIL = (
    'The whole surface is one boundary, so no inlet or outlet can be '
    'applied to it. Split by angle before meshing.')
#: DP-6594. The angle Split by angle cuts at, in degrees, and its box.
SPLIT_ANGLE_RANGE = (1.0, 179.0)
SPLIT_ANGLE_DIALOG_WIDTH = 360
SPLIT_ANGLE_BOX_WIDTH = 110
#: `_renameTarget`'s answer for a volume row, which this Rename refuses.


def used_in(action, keys) -> str:
    """Which settings use the geometry rows *keys*, and what *action* does to
    each, for the box that asks for it; ``''`` where none does."""
    rows = configuration_view(app.facadeClient).getElements('geometry')
    wanted = {str(key) for key in keys}
    names = {str(key): str(row.value('name'))
             for key, row in rows.items() if str(key) in wanted}
    if not names:
        return ''
    uses = query(app.facadeClient, 'geometry.patches.list',
                 {'used_in': True}).payload.get('used_in')
    if not isinstance(uses, dict):
        return ''
    return display_unit.in_text(what_happens(names, uses, action))


def _below(text) -> str:
    return f'\n\n{text}' if text else ''


def built_model_reason(tr, built) -> str:
    """DP-5717/DP-5719. Why the boundary tools are off after a geometry
    build that replaced the model, said the same in the table and the tree."""
    rows = list(built.get('patches') or ())
    replaced = ', '.join(built.get('replaced') or ())
    if not replaced:                                         # DP-8105
        return str(tr(
            '{0} boundaries of the model made with Build solid. Rename them '
            'in the physical-group table of the geometry builder.')).format(
                len(rows))
    return str(tr(
        '{0} boundaries of the model the geometry build made; it replaced '
        '{1}. Rename them in the physical-group table of the geometry '
        'builder: rename, merge and split here act on the prepared patches '
        'the build replaced.')).format(len(rows), replaced)


class FeatureAngleDialog(QDialog):
    """DP-6594 (dialog review 2026-12-04). The angle Split by angle cuts at.

    A plain input dialog put the explanation on one long line above a 560 px
    box holding four characters, with no range or unit in sight. This is a
    small form: 'Feature angle', a compact box from 1 to 179 deg, and the
    explanation wrapped underneath.
    """

    def __init__(self, parent, title, note, value):
        super().__init__(parent)
        self.setObjectName('featureAngleDialog')
        self.setWindowTitle(title)
        layout = QVBoxLayout(self)
        form = QFormLayout()
        low, high = SPLIT_ANGLE_RANGE
        self.angle = LimitedNumber(self, minimum=low, maximum=high,
                                   value=min(max(float(value), low), high),
                                   decimals=1, unit='deg',
                                   width=SPLIT_ANGLE_BOX_WIDTH)
        self.angle.setObjectName('featureAngle')
        self.angle.setToolTip(self.tr('From 1 to 179 deg'))
        self.note = InfoHint(note, self)
        self.note.setObjectName('featureAngleNote')
        form.addRow(self.tr('Feature angle'), with_hint(
            unit_cell(self.angle, 'deg', self), self.note, self, stretch=False))
        layout.addLayout(form)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel, self)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.setFixedWidth(SPLIT_ANGLE_DIALOG_WIDTH)

    def value(self) -> float:
        return float(self.angle.value())


class BoundaryOperations:
    """Rename, merge, split and split-by-angle, without a list of their own.

    The four routes into `geometry.patches.*` were written against the rows of
    one table. They are the same four routes whatever holds the selection, so
    the host supplies it: `_selectedPatches()` says which boundaries are
    chosen, `_say()` where a refusal is written, `_featureAngleDegrees()` what
    angle to cut at (``None`` when the person cancelled), `_splitTarget()`
    which geometry a split by angle cuts, and `refresh()` how the host
    re-reads the manifest after a write. The host is a QWidget, so it is also the parent every dialog
    opens on.
    """

    def _selectedPatches(self):
        raise NotImplementedError

    def _say(self, text):
        raise NotImplementedError

    def _featureAngleDegrees(self, then):
        """``then(angle)``, or ``then(None)`` when cancelled (Plan 50 IP19:
        asked without a nested event loop)."""
        then(float(DEFAULT_FEATURE_ANGLE_DEG))

    def _splitTarget(self):
        """``(geometry_id or None, what it is called or None, refusal)``.

        The geometry of the first selected boundary; with none selected the
        facade takes the case's only geometry or refuses.
        """
        selected = [item.get('geometry_id') for item in self._selectedPatches()
                    if item.get('geometry_id')]
        return (selected[0] if selected else None), None, None

    def refresh(self):
        raise NotImplementedError

    def _usedIn(self, action, chosen, geometryId=None):
        """What uses the boundaries *chosen* (or every one of the file
        *geometryId*) and what *action* does to it: the lines of its box."""
        wanted = {str(item.get('patch_uuid')) for item in chosen or ()}
        keys = {str(item.get('tree_id')) for item in chosen or ()}
        try:
            rows = configuration_view(app.facadeClient).getElements('geometry')
            return used_in(action, [
                key for key, row in rows.items()
                if row.value('gType') != GeometryType.VOLUME.value
                and (str(key) in keys
                     or str(row.value('patchUuid') or '-') in wanted
                     or geometryId and str(row.value('geometryId'))
                     == str(geometryId))])
        except (AttributeError, FacadeError, KeyError, LookupError, TypeError,
                ValueError):
            return ''

    def _runPatchEdit(self, operation, parameters):
        # C31-12. Scheduled instead of run on the GUI thread: merging,
        # splitting and renaming boundaries all rewrite the geometry manifest
        # and the panel froze for the whole of each one.
        outcome = None

        def ran(result):
            nonlocal outcome
            if closed_case.left():                              # DP-8104
                return
            if isinstance(result, FailedResult):
                # The refusal is written *after* the redraw, not before it:
                # `refresh()` ends by setting this same label to the boundary
                # count, so a refusal announced first was overwritten by the
                # redraw that followed it and the user was told nothing.
                self.refresh()
                self._say(result.message)
                outcome = False
                return
            self.refresh()
            self.geometryChanged.emit()
            # DP-7410. After the redraw, for the same reason as a refusal.
            told = getattr(result, 'warnings', None)
            if isinstance(told, (list, tuple)) and told:
                self._say(' '.join(told))
            outcome = True

        submit(app.facadeClient, operation, parameters, then=ran)
        # ``True``/``False`` once the facade has answered -- which is what a
        # caller sees when there is no loop to schedule onto. ``None`` means
        # the write is in flight, and its answer reaches the panel rather
        # than the caller.
        return outcome

    def _splitByFeatureAngle(self):
        """Preview the cut, say what it makes, and apply it when told to."""
        geometryId, label, why = self._splitTarget()
        if why:
            self._say(why)
            return False
        # Plan 50 IP19. The angle and the question are asked without a nested
        # loop; an answer given at once (a test's seam) still reaches the
        # caller as before, and one given later reaches the panel.
        result = []
        self._featureAngleDegrees(
            lambda angle: result.append(self._splitAtAngle(angle, geometryId, label)))
        return result[0] if result else None

    def _splitAtAngle(self, angle, geometryId, label):
        if angle is None:
            return None
        parameters = {'angle_deg': float(angle)}
        if geometryId:
            parameters['geometry_id'] = geometryId
        outcome = None

        # C31-12. Both trips through the facade are scheduled: the preview
        # cut and the split it confirms. The question dialog still opens only
        # once the preview has answered -- same order, but the window stays
        # alive while a feature-angle preview runs over a large surface.
        def previewed(result):
            nonlocal outcome
            outcome = False
            if isinstance(result, FailedResult):
                self._say(result.message)
                return
            preview = result.payload
            count = int(preview.get('count') or 0)
            if count < 2:
                self._say(self.tr(
                    'No feature edge sharper than {0:g}°: the surface stays one '
                    'boundary. Try a smaller angle.').format(parameters['angle_deg']))
                return
            def answered(answer):
                nonlocal outcome
                if answer != QMessageBox.StandardButton.Yes:
                    return
                parameters['geometry_id'] = (preview.get('geometry_id')
                                             or parameters.get('geometry_id'))
                outcome = self._runPatchEdit('geometry.patches.split_by_angle',
                                             parameters)

            messages.askQuestion(
                self, self.tr('Split by feature angle'),
                self.tr('Split {2} into {0} boundaries at {1:g}°?\n\n'
                        'This writes a new geometry revision; the current one stays '
                        'recoverable from the Revisions strip.').format(
                            count, parameters['angle_deg'],
                            label or self.tr('the surface'))
                + _below(self._usedIn(SPLIT, (), preview.get('geometry_id')
                                      or parameters.get('geometry_id'))),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.Yes, then=answered)

        submit(app.facadeClient, 'geometry.patches.split_by_angle',
               {**parameters, 'preview': True}, then=previewed)
        return outcome

    def _renameTo(self, patch, name):
        """Move one boundary name, in both of the stores that hold it."""
        before = str(patch.get('name') or '')
        if not patch or name == before:
            return None
        # A boundary that also has a tree row has its name in two stores, and
        # editing here used to move only one of them: the tree kept showing
        # the old name. geometry.rename moves both. A patch with no row of its
        # own - one produced by a merge or a feature split - has only the
        # manifest to move, so that path stays.
        # DP-820. A patch reached from a tree row knows which row: rename
        # that one, rather than whichever row happens to carry the old name.
        geometry_id = patch.get('tree_id') or self._geometryIdNamed(before)
        if geometry_id is not None:
            return self._runPatchEdit(
                'geometry.rename',
                {'geometry_id': geometry_id, 'name': name})
        return self._runPatchEdit('geometry.patches.rename', {
            'patch_uuid': patch.get('patch_uuid'), 'name': name})

    @classmethod
    def _geometryIdNamed(cls, name):
        """The tree row this boundary belongs to, when there is one."""
        found = cls._geometryIdsNamed([name])
        return found[0] if len(found) == 1 else None

    @staticmethod
    def _geometryIdsNamed(names):
        """The tree rows these boundaries belong to, in the order asked.

        One checkout for the whole selection: this runs on every change of
        the table's selection, and re-reading the project per row would put
        a database read behind each arrow-key press.
        """
        wanted = [str(value) for value in names or () if value]
        if (not wanted or app.facadeClient is None
                or not app.facadeClient.has_case()):
            return []
        try:
            db = app.facadeClient.checkout()
            keys = db.getKeys(
                'geometry',
                lambda _key, element: str(element.get('name')) in set(wanted))
            by_name = {}
            for key in keys:
                name = str(db.getElement('geometry', key).value('name'))
                # A name carried by two rows identifies neither of them.
                by_name[name] = None if name in by_name else str(key)
        except (FacadeError, KeyError, TypeError, ValueError):
            return []
        return [by_name[name] for name in wanted
                if by_name.get(name) is not None]

    def _mergeSelectedPatches(self):
        chosen = self._selectedPatches()
        if len(chosen) < 2:
            self._say(self.tr('Select two or more boundaries to merge.'))
            return None
        result = []

        def answered(name, accepted):
            if not accepted or not name.strip():
                return
            result.append(self._runPatchEdit('geometry.patches.merge', {
                'patch_uuids': [item.get('patch_uuid') for item in chosen],
                'name': name.strip()}))

        used = self._usedIn(MERGE, chosen)
        dialogs.getText(
            self, self.tr('Merge boundaries'),
            self.tr('{0}Name for the merged boundary').format(
                f'{used}\n\n' if used else ''),
            text=chosen[0].get('name') or '', then=answered)
        return result[0] if result else None

    def _splitRefusal(self, chosen) -> str:
        """Why Split merged cannot act on *chosen*, or ``''`` if it can."""
        if len(chosen) != 1:
            return self.tr('Select one merged boundary to split.')
        if int(chosen[0].get('member_count') or 1) < 2:
            return self.tr('The selected boundary was not merged.')
        return ''

    def _splitSelectedPatch(self):
        chosen = self._selectedPatches()
        why = self._splitRefusal(chosen)
        if why:
            self._say(why)
            return None
        result = []

        def split():
            result.append(self._runPatchEdit('geometry.patches.split', {
                'patch_uuid': chosen[0].get('patch_uuid')}))

        # Undo brings the merge back, so it is asked only where settings of
        # the boundary go to the pieces.
        used = self._usedIn(SPLIT, chosen)
        if not used:
            split()
        else:
            messages.askQuestion(
                self, self.tr('Split merged'),
                self.tr('Split {0} into the faces it was made from?').format(
                    chosen[0].get('name')) + _below(used),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.Yes,
                then=lambda answer: answer == QMessageBox.StandardButton.Yes
                and split())
        return result[0] if result else None


class BoundaryActions(QWidget, BoundaryOperations):
    """The four operations, acting on the geometry list's own selection.

    DP-B1. The page carried the tree and, under it, a table of the same
    boundaries -- and only the table could be edited, so the row the user was
    reading was never the row the user could rename. This widget is what is
    left of that table once the rows are gone: four `QAction` objects, put on
    the tree's context menu and on a row of buttons under the tree, so both
    routes reach the same four operations on the same selection.
    """

    geometryChanged = Signal()

    def __init__(self, selectedIds=None, parent=None):
        super().__init__(parent)
        self.setObjectName('geometryBoundaryActions')
        self._selectedIds = selectedIds if selectedIds is not None else list
        self._patches = []
        self._build()

    # -- construction ------------------------------------------------------ #

    def _build(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)

        self._renameAction = QAction(self.tr('Rename…'), self)
        self._renameAction.setToolTip(self.tr(
            'Give the selected boundary the name the solver will see. With '
            'several selected, name them all at once.'))
        self._renameAction.triggered.connect(self._renameSelected)
        self._mergeAction = QAction(self.tr('Merge selected…'), self)
        self._mergeAction.setToolTip(self.tr(
            'Make one boundary out of the selected ones. An inlet is one '
            'boundary condition, not forty CAD faces.'))
        self._mergeAction.triggered.connect(self._mergeSelectedPatches)
        self._splitAction = QAction(self.tr('Split merged'), self)
        self._splitAction.setToolTip(self.tr(
            'Put back the faces a merged boundary was made from'))
        self._splitAction.triggered.connect(self._splitSelectedPatch)
        # Plan 28 WP7. A single-solid STL is one boundary and the three
        # operations above have nothing to work on. This is where its
        # sub-surfaces come from: cut along the edges sharper than the angle,
        # one boundary per smooth piece, on both engines.
        self._angleAction = QAction(self.tr('Split by angle…'), self)
        # DP-6661. A tool button reads the action's icon text, and Qt makes
        # that from the text with a trailing ellipsis stripped (U+2026 too, in
        # the Qt this ships on), so the row read 'Split by angle' while the
        # menu read 'Split by angle…'. The button opens a dialog, so it keeps
        # the ellipsis.
        self._angleAction.setIconText(self._angleAction.text())
        self._angleAction.setToolTip(self.tr(SPLIT_BY_ANGLE_TOOLTIP))
        self._angleAction.triggered.connect(self._splitByFeatureAngle)

        # R51/R128. Controls that each refuse to shrink below their own label
        # add up to more width than this column has; the row wraps.
        #
        # DP-6102 (user, 2026-10-31). Rename, merge and split merged are edits
        # of the selected rows and live on the list's right-click menu (and
        # Rename in Edit surface, by double-click); the `Edit boundaries`
        # menu button repeated them. DP-6101. The feature angle box beside
        # Split by angle read as a page setting and fed that one button: the
        # angle is now asked when Split by angle opens. The row is the one
        # button that makes boundaries out of a surface that has none.
        row = FlowLayout()
        row.addWidget(self._buttonFor(self._angleAction))
        layout.addLayout(row)
        #: DP-6096. The step's lock; the actions are shared with the list's
        #: right-click menu, which a disabled widget does not reach.
        self._locked = False
        self._builtReason = ''
        #: The project angle the last split was asked at, offered next time.
        self._lastAngle = None

        self._note = QLabel(self)
        self._note.setObjectName('geometryBoundaryNote')
        # DP-B1. Hidden while it says nothing: this page has to fit the
        # navigation column with its folds shut, and a permanently mounted
        # two-line note is height nothing is reading.
        # DP-8330. It wraps rather than widening the column: a longer
        # sentence was cut at the edge ("Rename them in the p").
        self._note.setTextFormat(Qt.TextFormat.PlainText)
        self._note.setMinimumWidth(0)
        self._note.setSizePolicy(QSizePolicy.Policy.Ignored,
                                 QSizePolicy.Policy.Preferred)
        self._note.setWordWrap(True)
        self._note.setVisible(False)
        layout.addWidget(self._note)

    @staticmethod
    def _objectNameFor(action):
        stem = action.text().replace('…', '').replace(' ', '')
        return f'{stem[0].lower()}{stem[1:]}Boundary'

    def _buttonFor(self, action):
        # A QToolButton, because it is the only button Qt lets an action
        # drive: `setDefaultAction` takes the label, the tooltip and the
        # enabled state off the action, which is what keeps this row and the
        # context menu from drifting into two spellings of one operation.
        button = QToolButton(self)
        button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
        button.setDefaultAction(action)
        button.setObjectName(self._objectNameFor(action))
        fit_to_text(button)
        return button

    # -- what the host supplies -------------------------------------------- #

    def boundaryActions(self):
        """The four operations, as the objects both routes share."""
        return (self._renameAction, self._mergeAction, self._splitAction,
                self._angleAction)

    def _featureAngleDegrees(self, then):
        """The angle to cut at, asked now; ``then(None)`` when cancelled.

        DP-6101. Asked by Split by angle itself, starting from the project
        angle (or the one asked last), instead of a box on the page that
        read as a page setting.
        """
        start = (self._lastAngle if self._lastAngle is not None
                 else project_feature_angle())

        def answered(angle, accepted):
            if not accepted:
                then(None)
                return
            self._lastAngle = float(angle)
            then(float(angle))

        low, high = SPLIT_ANGLE_RANGE
        if dialogs._patched(QInputDialog, 'getDouble',
                            dialogs._INPUT_STATICS) is not None:
            # A test answering QInputDialog.getDouble answers this prompt.
            # DP-6451. The prompt is one literal at the call so the label
            # census (DP-208) can read it, and it ends with its unit
            # (DP-223); it repeats the tooltip's words.
            dialogs.getDouble(
                self, self.tr('Split by angle'),
                self.tr('Two triangles stay on one boundary while their '
                        'normals differ by less than this feature angle (deg)'),
                float(start), low, high, 1, then=answered)
            return
        # DP-6594. A small form, not the input dialog's long line: the same
        # words, wrapped under the box.
        dialog = FeatureAngleDialog(
            self, self.tr('Split by angle'),
            self.tr('Two triangles stay on one boundary while their '
                    'normals differ by less than this feature angle (deg)'),
            start)

        def finished(result):
            answered(dialog.value(), result == QDialog.DialogCode.Accepted)
            dialog.deleteLater()

        dialogs.openDialog(dialog, finished,
                           modality=Qt.WindowModality.ApplicationModal)

    def _splitTarget(self):
        """``(geometry_id or None, body name or None, refusal or None)``.

        DP-6094. On a case of several bodies Split by angle sent no geometry
        unless a surface row was selected, and the facade's refusal ("a
        geometry_id is required") reached only this one-line note; with a
        surface selected it re-split the whole file while asking about "the
        surface". The body is now the one the selection belongs to -- a body
        row or any of its surfaces -- and the question names it.
        """
        keys = [str(key) for key in self._selectedIds()]
        rows = self._treeRows(keys)
        byPatch = {str(patch.get('patch_uuid')): str(patch['geometry_id'])
                   for patch in self._patches if patch.get('geometry_id')}
        chosen = set()
        for row in rows.values():
            # A row without its geometryId still names its boundary.
            geometryId = row.get('geometryId') or byPatch.get(
                str(row.get('patchUuid')))
            if geometryId:
                chosen.add(str(geometryId))
        if keys and not chosen:
            chosen = {str(patch['geometry_id'])
                      for patch in self._selectedPatches()
                      if patch.get('geometry_id')}
        if not keys:
            chosen = {str(patch['geometry_id']) for patch in self._patches
                      if patch.get('geometry_id')}
            if len(chosen) > 1:
                return None, None, self.tr(
                    'Select the body to split by angle (or one of its '
                    'surfaces).')
            if not self._patches:                                # DP-8330
                return None, None, self.tr(
                    'There is no imported geometry to split.')
        elif len(chosen) != 1:
            return None, None, self.tr(
                'Split by angle cuts one body: select one body, or surfaces '
                'of one body only.')
        geometryId = next(iter(chosen)) if chosen else None
        return geometryId, self._bodyName(geometryId), None

    @staticmethod
    def _bodyName(geometryId):
        """The name of the body row standing for this imported file."""
        if (not geometryId or app.facadeClient is None
                or not app.facadeClient.has_case()):
            return None
        try:
            db = configuration_view(app.facadeClient)
            for key, element in db.getElements('geometry').items():
                if (str(element.value('geometryId') or '') == geometryId
                        and element.value('gType')
                        == GeometryType.VOLUME.value):
                    return str(element.value('name'))
        except (FacadeError, KeyError, LookupError, TypeError, ValueError):
            return None
        return None

    def setLocked(self, locked):
        """DP-6096. The step's lock reaches the shared menu actions too."""
        self._locked = bool(locked)
        self.selectionChanged()

    def selectionChanged(self):
        """Enable each action for the lock, the built model and the rows
        selected now; Split by angle needs one body to cut."""
        off = self._locked or bool(self._builtReason)
        for action in self.boundaryActions():
            if not hasattr(action, '_plainTip'):
                action._plainTip = action.toolTip()
            action.setEnabled(not off)
            action.setToolTip(self._builtReason or action._plainTip)
        if not off:
            why = self._splitTarget()[2]
            self._angleAction.setEnabled(why is None)
            if why:
                self._angleAction.setToolTip(display_unit.in_text(why))
            why = self._splitRefusal(self._selectedPatches())
            self._splitAction.setEnabled(not why)        # DP-9169
            if why:
                self._splitAction.setToolTip(why)

    def _say(self, text, detail=None):
        text = display_unit.in_text(text)
        self._note.setText(text)
        self._note.setToolTip(detail if detail is not None else text)
        self._note.setVisible(bool(text))

    def _selectedPatches(self):
        """The manifest rows behind the geometry rows the tree has selected.

        DP-820. These were looked up by matching the tree row's key against
        the manifest row's ``geometry_id``. The two are different ids: the
        tree key is the row's key in the project, and ``geometry_id`` is the
        artifact store's id for the imported file, which every piece of one
        split shares. So nothing the tree selected ever matched, and Rename,
        Merge and Split merged on the list's context menu did nothing.

        A tree row carries the boundary it stands for as ``patchUuid``
        (DP-383), so that is what is matched now. Each patch returned also
        carries ``tree_id``, the row it was reached from, so a rename goes to
        exactly that row. A row stamped before ``patchUuid`` existed falls
        back to its name; a volume row stands for no single boundary and
        matches nothing.

        Plan 37 UF1 (DP-1024). The last fallback compared the tree row's key
        with the manifest's ``geometry_id`` -- the same two different ids
        DP-820 describes, so it never matched. It now compares the artifact
        id the row carries as ``geometryId`` and takes the boundary only when
        that file holds exactly one.
        """
        byUuid, byName, byArtifact = {}, {}, {}
        for patch in self._patches:
            if patch.get('patch_uuid'):
                byUuid.setdefault(str(patch['patch_uuid']), patch)
            if patch.get('name'):
                # A name two boundaries carry identifies neither of them.
                name = str(patch['name'])
                byName[name] = None if name in byName else patch
            if patch.get('geometry_id'):
                byArtifact.setdefault(str(patch['geometry_id']),
                                      []).append(patch)
        keys = [str(key) for key in self._selectedIds()]
        rows = self._treeRows(keys)
        out = []
        for key in keys:
            row = rows.get(key)
            patch = None
            if row is not None:
                if row.get('gType') == GeometryType.VOLUME.value:
                    continue
                uuid = row.get('patchUuid')
                if uuid:
                    patch = byUuid.get(str(uuid))
                if patch is None and row.get('name'):
                    patch = byName.get(str(row.get('name')))
                if patch is None and row.get('geometryId'):
                    pieces = byArtifact.get(str(row.get('geometryId')), [])
                    # A file cut into several boundaries does not say which
                    # of them this row is.
                    if len(pieces) == 1:
                        patch = pieces[0]
            if patch is not None:
                out.append({**patch, 'tree_id': key})
        return out

    @staticmethod
    def _treeRows(keys):
        """``{key: {name, gType, patchUuid, geometryId}}`` for these rows."""
        if (not keys or app.facadeClient is None
                or not app.facadeClient.has_case()):
            return {}
        out = {}
        try:
            db = app.facadeClient.checkout()
            for key in keys:
                if not db.hasElement('geometry', key):
                    continue
                element = db.getElement('geometry', key)
                out[key] = {field: element.value(field)
                            for field in ('name', 'gType', 'patchUuid',
                                          'geometryId')}
        except (FacadeError, KeyError, TypeError, ValueError):
            return out
        return out

    def refresh(self):
        try:
            payload = query(app.facadeClient, 'geometry.patches.list').payload
        except (FacadeError, OSError, RuntimeError, ValueError) as error:
            self._patches = []
            self.selectionChanged()
            self._say(self.tr('Boundaries unavailable: {0}').format(error))
            return
        self._patches = list(payload.get('patches', []))
        # DP-5719. After a geometry build that replaced the model, the
        # prepared patches these four act on are not what the run publishes;
        # the built surfaces are renamed in the build's physical-group table.
        built = payload.get('built_model') or {}
        reason = built_model_reason(self.tr, built) if built else ''
        self._builtReason = reason
        self.selectionChanged()
        if built:
            self._say(reason)
        elif payload.get('single_boundary'):
            self._say(self.tr(SINGLE_BOUNDARY_NOTE),
                      self.tr(SINGLE_BOUNDARY_DETAIL))
        else:
            self._say('')

    # -- the operations ---------------------------------------------------- #

    def _renameTarget(self):
        """``(patch, None)`` for the one row to rename, or ``(None, why)``.

        Plan 37 UF1 (DP-1024). Rename used to need the row to match exactly
        one boundary in the patch manifest, and said so only in a note under
        the list that was elided to a few words -- so to the user Rename
        opened nothing. A primitive from the Add dialog has no manifest
        boundary at all, and a row imported since the list was last read had
        none it knew of. Neither needs one: ``geometry.rename`` renames the
        tree row, and moves the manifest name too when there is one. So a
        row that matches no boundary is renamed by its own id, and the only
        refusals left are the ones the user can act on.
        """
        if app.facadeClient is None or not app.facadeClient.has_case():
            return None, self.tr('No case is open, so there is nothing to '
                                 'rename.')
        keys = [str(key) for key in self._selectedIds()]
        if not keys:
            return None, self.tr(
                'No row is selected in the geometry list. Select the one '
                'row to rename, then choose Rename again.')
        key = keys[0]
        row = self._treeRows(keys).get(key)
        if row is None:
            return None, self.tr(
                'The selected row (id {0}) is no longer in the case, so '
                'there is nothing to rename. Another edit may have removed '
                'or replaced it.').format(key)
        if row.get('gType') == GeometryType.VOLUME.value:
            # DP-9239. The body itself: geometry.rename takes its region and
            # what is named after it along.
            return {'name': str(row.get('name') or ''), 'tree_id': key,
                    'body': True}, None
        chosen = self._selectedPatches()
        if len(chosen) == 1:
            # Plan 37 UF20 (F1). The rename is of this row, so the name it
            # replaces -- and the one the dialog offers -- is the name the row
            # shows. The manifest boundary can carry another: an imported
            # STL's is the solid's name, which is also the volume's, and the
            # dialog offered ``sphere`` for the row ``sphere_surface``.
            shown = str(row.get('name') or '')
            return {**chosen[0], 'name': shown or chosen[0].get('name')}, None
        return {'name': str(row.get('name') or ''), 'tree_id': key}, None

    def _renameSeveral(self, keys):
        """New names for the rows *keys*, seen beside the old before OK."""
        try:
            rows = {str(key): str(row.value('name') or '') for key, row in
                    configuration_view(app.facadeClient)
                    .getElements('geometry').items()}
            names = {key: rows[key] for key in keys}
        except (FacadeError, KeyError, LookupError, TypeError) as error:
            self._say(str(error))
            return None
        result = []
        dialog = RenameManyDialog(self, names, [
            name for key, name in rows.items() if key not in names])

        def finished(code):
            if code == QDialog.DialogCode.Accepted:
                result.append(self._runPatchEdit(
                    'geometry.rename_many', {'names': dialog.names()}))
            dialog.deleteLater()

        dialogs.openDialog(dialog, finished,
                           modality=Qt.WindowModality.ApplicationModal)
        return result[0] if result else None

    def _renameSelected(self):
        keys = [str(key) for key in self._selectedIds()]
        if (len(keys) > 1 and app.facadeClient is not None
                and app.facadeClient.has_case()):
            return self._renameSeveral(keys)
        patch, why = self._renameTarget()
        if patch is None:
            messages.information(self, self.tr('Rename'), why)
            return None
        result = []

        def answered(name, accepted):
            if accepted and name.strip():
                result.append(self._renameTo(patch, name.strip()))

        shown = str(patch.get('name') or '')
        # DP-9239. Two calls, so that each prompt is a literal at its call.
        if patch.get('body'):
            dialogs.getText(self, self.tr('Rename body'), self.tr('Body name'),
                            text=shown, then=answered)
        else:
            dialogs.getText(self, self.tr('Rename boundary'),
                            self.tr('Boundary name'),
                            text=shown, then=answered)
        return result[0] if result else None


class BoundaryPanel(QWidget, BoundaryOperations):
    """The boundary list and the four operations that edit it.

    Emits `geometryChanged` when an edit writes a new geometry revision, so
    whatever page is hosting the panel can re-read the tree, the findings and
    the revision strip it also shows.
    """

    geometryChanged = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName('boundaryPanel')
        self._build()

    # -- construction ------------------------------------------------------ #

    def _build(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        note = InfoHint(self.tr(
            'Rename a boundary in place. Select several and merge them into '
            'one — an inlet is one boundary condition, not forty CAD faces. '
            'Splitting a merged boundary restores the faces it was made from.'),
            self)
        note.setObjectName('boundaryPanelHint')
        layout.addWidget(note, 0, Qt.AlignmentFlag.AlignRight)

        self._patchTable = QTableWidget(0, 3, self)
        self._patchTable.setObjectName('boundaryPatchTable')
        self._patchTable.setAccessibleName(self.tr('Boundary patches'))
        self._patchTable.setHorizontalHeaderLabels([
            self.tr('Name'), self.tr('Geometry'), self.tr('Sub-surfaces')])
        self._patchTable.horizontalHeader().setSectionResizeMode(
            0, QHeaderView.ResizeMode.Stretch)
        self._patchTable.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows)
        self._patchTable.setSelectionMode(
            QAbstractItemView.SelectionMode.ExtendedSelection)
        self._patchTable.itemChanged.connect(self._renamePatch)
        self._patchTable.itemSelectionChanged.connect(self._highlightPatches)
        self._patchTable.itemSelectionChanged.connect(self._offerSplit)
        layout.addWidget(self._patchTable, 1)
        self.fitPatchTable()

        self._patchNote = QLabel(self)
        self._patchNote.setObjectName('boundaryPatchNote')
        self._patchNote.setWordWrap(True)
        layout.addWidget(self._patchNote)

        # R51/R128. Four controls that each refuse to shrink below their own
        # label add up to more width than this panel has, and a QHBoxLayout
        # answered by overdrawing them: `Split merge` was painted over by
        # `Feature ang`, and `Split by feature angle...` ran off the right
        # edge with no scrollbar and no way to widen the panel. The row wraps
        # to a second line instead.
        buttons = FlowLayout()
        self._mergePatches = QPushButton(self.tr('Merge selected…'), self)
        self._mergePatches.setObjectName('mergeBoundaryPatches')
        self._mergePatches.clicked.connect(self._mergeSelectedPatches)
        self._splitPatch = QPushButton(self.tr('Split merged'), self)
        self._splitPatch.setObjectName('splitBoundaryPatch')
        self._splitPatch.clicked.connect(self._splitSelectedPatch)
        buttons.addWidget(self._mergePatches)
        buttons.addWidget(self._splitPatch)
        # Plan 28 WP7. A single-solid STL is one boundary and the two buttons
        # above have nothing to work on. This is where its sub-surfaces come
        # from: cut along the edges sharper than the angle, one boundary per
        # smooth piece, on both engines.
        # DP-6125. The page also has the project's `Feature angle` (feature
        # edges); this one is the cut angle of the split, named for it.
        angleLabel = QLabel(self.tr('Split angle'), self)
        self._featureAngle = CompactDoubleSpinBox(self)
        self._featureAngle.setObjectName('featureSplitAngle')
        self._featureAngle.setAccessibleName(self.tr('Split angle in degrees'))
        self._featureAngle.setRange(1.0, 179.0)
        self._featureAngle.setDecimals(1)
        self._featureAngle.setSingleStep(5.0)
        seed_from_project(self._featureAngle)
        self._featureAngleTyped = False
        self._featureAngle.valueChanged.connect(self._markAngleTyped)
        self._featureAngle.setToolTip(self.tr(FEATURE_ANGLE_TOOLTIP))
        angleLabel.setBuddy(self._featureAngle)
        # R128. `Split by feature angle...` is wider than the whole content
        # panel, so wrapping the row was not enough on its own. The spin box
        # it sits beside already says which angle, and the tooltip the rest.
        self._splitByAngle = QPushButton(self.tr('Split by angle…'), self)
        self._splitByAngle.setObjectName('splitByFeatureAngle')
        self._splitByAngle.setToolTip(self.tr(SPLIT_BY_ANGLE_TOOLTIP))
        self._splitByAngle.clicked.connect(self._splitByFeatureAngle)
        for button in (self._mergePatches, self._splitPatch,
                       self._splitByAngle):
            fit_to_text(button)
        fit_to_text(angleLabel, padding=4)
        # The label names the spin box beside it, so the two wrap as one item
        # or not at all: split across lines, `Feature angle` would read as a
        # heading for whatever button followed it.
        self._featureAngleBox = QWidget(self)
        self._featureAngleBox.setObjectName('featureSplitAngleBox')
        angleRow = QHBoxLayout(self._featureAngleBox)
        angleRow.setContentsMargins(0, 0, 0, 0)
        angleRow.addWidget(angleLabel)
        angleRow.addWidget(self._featureAngle)
        # DP-164. The degree sign used to be a Qt suffix inside the box,
        # which made it part of the number: one of seven spellings of this
        # unit across the app, and the only one that moved as the value was
        # typed. `deg` in a `UnitLabel` beside the box is what every
        # registry-built row does.
        angleRow.addWidget(UnitLabel('deg'))
        buttons.addWidget(self._featureAngleBox)
        buttons.addWidget(self._splitByAngle)
        layout.addLayout(buttons)

    # -- what the operations ask of the host ------------------------------- #

    def _say(self, text):
        self._patchNote.setText(display_unit.in_text(text))

    def _featureAngleDegrees(self, then):
        then(float(self._featureAngle.value()))

    # -- the list ---------------------------------------------------------- #

    def _markAngleTyped(self, _value=None):
        """A box the user changed is theirs; a project change does not move it."""
        self._featureAngleTyped = True

    def _seedAngleFromProject(self):
        """Plan 42 SG5. Start from the project angle until the user types."""
        if not getattr(self, '_featureAngleTyped', False):
            seed_from_project(self._featureAngle)

    def forgetCase(self) -> None:
        """DP-8168. The next project starts from its own feature angle."""
        self._featureAngleTyped = False

    def refresh(self):
        self._seedAngleFromProject()
        try:
            payload = query(app.facadeClient, 'geometry.patches.list').payload
        except (FacadeError, OSError, RuntimeError, ValueError) as error:
            self._patchNote.setText(
                self.tr('Boundaries unavailable: {0}').format(error))
            return
        rows = payload.get('patches', [])
        built = payload.get('built_model') or {}
        for button in (self._mergePatches, self._splitPatch,
                       self._splitByAngle, self._featureAngle):
            button.setEnabled(not built)
        self._splitByAngle.setEnabled(bool(rows) and not built)  # DP-8330
        if built:
            self._showBuiltModel(built)
            return
        # Blocked while filling: every setItem emits itemChanged, and an
        # unguarded handler would send a rename for each row it just drew.
        with QSignalBlocker(self._patchTable):
            self._patchTable.setRowCount(len(rows))
            for row, patch in enumerate(rows):
                name = QTableWidgetItem(patch.get('name') or '')
                name.setData(Qt.ItemDataRole.UserRole, patch)
                self._patchTable.setItem(row, 0, name)
                for column, value in ((1, patch.get('geometry_name') or ''),
                                      (2, str(patch.get('member_count', 1)))):
                    item = QTableWidgetItem(value)
                    item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                    self._patchTable.setItem(row, column, item)
        self.fitPatchTable()
        self._offerSplit()
        if payload.get('single_boundary'):
            self._patchNote.setText(self.tr(
                'The whole surface is one boundary, so no inlet or outlet can '
                'be applied to it. Split the geometry before meshing.'))
        else:
            self._patchNote.setText(self.tr('{0} boundaries.').format(
                payload.get('count', len(rows))))
        written = str(payload.get('written_names') or '')       # DP-7892
        if written:
            self._patchNote.setText(f'{self._patchNote.text()} {written}')

    def fitPatchTable(self) -> None:
        """Give the patch table the height of its rows (DP-6125).

        Inside the page's scroll area the table's stretch has nothing to
        take, so it was drawn two rows high with the names behind a scroll
        bar. It asks for its rows, up to eight.

        Plan 50 (the Preparation rule, Plan 44): never for rows it does not
        have. A three-row floor drew blank area under an empty or short
        table, so an empty table asks for nothing.
        """
        table = self._patchTable
        rows = min(table.rowCount(), 8)
        if rows == 0:
            table.setMinimumHeight(0)
            return
        table.setMinimumHeight(table.horizontalHeader().height()
                               + rows * table.verticalHeader().defaultSectionSize()
                               + 2 * table.frameWidth())

    def _showBuiltModel(self, built):
        """DP-5717. The boundaries of the model a geometry build made.

        A Gmsh build that replaced the prepared surfaces (delete the pipe,
        draw a slab, 2D case) leaves a model whose boundaries are the
        build's groups and the new faces, named as the run names them. The
        prepared rows are no longer what the solver will see, so the table
        lists the built ones; they are renamed in the physical-group table
        of the geometry builder, so here they are read only.
        """
        rows = list(built.get('patches') or ())
        with QSignalBlocker(self._patchTable):
            self._patchTable.setRowCount(len(rows))
            for row, patch in enumerate(rows):
                values = (str(patch.get('name') or ''),
                          self.tr('Geometry build'),
                          str(patch.get('surfaces', 1)))
                for column, value in enumerate(values):
                    item = QTableWidgetItem(value)
                    item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                    if column == 0:
                        item.setData(Qt.ItemDataRole.UserRole,
                                     {**dict(patch), 'built': True})
                        item.setToolTip(str(patch.get('category') or ''))
                    self._patchTable.setItem(row, column, item)
        self.fitPatchTable()
        self._patchNote.setText(built_model_reason(self.tr, built))

    def _offerSplit(self):
        """DP-9169. Grey until a merged boundary is the one selected."""
        why = self._splitRefusal(self._selectedPatches())
        self._splitPatch.setEnabled(not why and self._splitByAngle.isEnabled())
        self._splitPatch.setToolTip(why)

    def _highlightPatches(self):
        """Say in the viewport which face the selected row is.

        R165. A split leaves five rows called `tee_1` .. `tee_5` and asks the
        user to name them inlet, outlet and wall. Clicking a row highlighted
        the row and nothing else: the model stayed uniformly blue, so which
        face each row stood for was unknowable, and every boundary condition
        downstream rests on getting that right. The boundaries are geometry
        rows (R169), so they are actors in the scene like any other surface,
        and the selection service is what colours them -- the same path the
        geometry tree uses, so a pick in the viewport and a click in this
        table agree with each other.
        """
        if app.window is None:
            return
        service = getattr(app, 'selectionService', None)
        if service is None:
            return
        keys = self._geometryIdsNamed(
            [str(item.get('name') or '') for item in self._selectedPatches()])
        try:
            known = {str(entity.stable_id) for entity in service.entities()}
            service.select([key for key in keys if key in known])
        except (FacadeError, KeyError, RuntimeError, TypeError, ValueError):
            return

    def _selectedPatches(self):
        rows = sorted({index.row()
                       for index in self._patchTable.selectedIndexes()})
        out = []
        for row in rows:
            item = self._patchTable.item(row, 0)
            if item is not None:
                out.append(item.data(Qt.ItemDataRole.UserRole) or {})
        return out

    # -- the operations ---------------------------------------------------- #

    def _renamePatch(self, item):
        if item.column() != 0:
            return
        patch = item.data(Qt.ItemDataRole.UserRole) or {}
        if not patch or patch.get('built'):
            return
        self._renameTo(patch, item.text().strip())
