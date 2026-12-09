#!/usr/bin/env python
# -*- coding: utf-8 -*-

from pathlib import Path

from PySide6.QtCore import QEvent, Qt
from PySide6.QtWidgets import (QAbstractSpinBox, QDialog, QDialogButtonBox,
                               QFileDialog, QFormLayout, QLabel,
                               QListWidgetItem, QMessageBox, QWidget)

from foammesh.app import app
from foammesh.core.facade import feature_angle
from foammesh.core.format_registry import foamcad_among
from foammesh.core.geometry.measure import format_size, union_bounds
from foammesh.core.geometry.units import UNIT_TO_M, suggest_unit
from foammesh.view.theming.metrics import CompactSpinBox, unit_cell
from .geometry_import_dialog_ui import Ui_ImportDialog
from widgets import async_message_box as messages


#: Offered in the order an engineer thinks of them, not alphabetically.
UNIT_CHOICES = (
    ('Millimetres (mm)', 'mm'),
    ('Metres (m)', 'm'),
    ('Centimetres (cm)', 'cm'),
    ('Inches (in)', 'inch'),
    ('Feet (ft)', 'ft'),
    ('Micrometres (µm)', 'um'),
)

#: Formats that declare their own length unit. Asking about them would invite
#: a user to overrule the file, which is how a correct model gets scaled wrong.
#: BREP is not one of them: it carries geometry only, so it has to be asked.
SELF_DESCRIBING = {'.step', '.stp', '.iges', '.igs'}

#: Formats whose size the dialog can read before import: a VTK reader gives
#: the box. A CAD file needs the OpenCASCADE import itself to be measured.
MEASURABLE = {'.stl', '.obj'}

#: The split dialog's own slider and validator: whole degrees, 0 to 180.
FEATURE_ANGLE_RANGE = (0, 180)

#: DP-6596 (dialog review 2026-12-04). What the import dialog's Feature angle
#: box takes: whole degrees from 1 to 179. 0 would cut at every facet edge and
#: 180 at none, so neither is a split a person means to ask for.
FEATURE_ANGLE_BOX = feature_angle.IMPORT_SPLIT_BOX

#: Every geometry suffix the file picker offers, for a dropped file. A
#: FoamCAD model, the native format, comes first.
GEOMETRY_SUFFIXES = ('.foamcad', '.stl', '.obj', '.step', '.stp', '.iges',
                     '.igs', '.brep')

#: The file picker's filters. It opens on the first, which shows every format.
FILE_FILTERS = (
    'Geometry (*.foamcad *.stl *.obj *.step *.stp *.iges *.igs *.brep)',
    'FoamCAD (*.foamcad)',
    'Surface (*.stl *.obj)',
    'CAD (*.step *.stp *.iges *.igs *.brep)',
)



def parseFeatureAngle(text) -> int:
    """The split feature angle, in whole degrees, or a plain refusal.

    DP-637 (field audit 0924 D-SH-03). The field used to be read with a bare
    ``float()`` outside any ``try``: ``60deg`` raised out of the import slot
    with nothing on screen, after the CAD half of a mixed selection had
    already been imported, and an empty field quietly meant "no split".
    """
    low, high = FEATURE_ANGLE_RANGE
    refusal = ValueError(
        f'Feature angle must be a whole number of degrees from {low} to '
        f'{high}; "{str(text or "").strip()}" is not. Untick "Split surface" '
        'to import without splitting.')
    try:
        value = int(str(text).strip())
    except (TypeError, ValueError):
        raise refusal from None
    if not low <= value <= high:
        raise refusal
    return value


class ImportDialog(QDialog):
    """Choose files, say what unit they are in, and optionally split them.

    **The unit is the point.** FoamMesh works in SI metres and an STL carries
    no unit at all, so importing a millimetre part as written puts the whole
    case a thousand times out of scale -- every size, every refinement level,
    every layer thickness computed from it. `units.py` has said so in its own
    docstring from the start ("STL files carry no units, so FoamMesh must let
    the user declare the import unit") and shipped a `suggest_unit` heuristic
    for exactly this dialog, which nothing ever called.
    """

    def __init__(self, parent, routeProbe=None):
        # Plan 54 R1. *routeProbe* is the runtime probe of the Target and
        # Mesher rows (a test gives its own; False leaves the rows out).
        super().__init__(parent)
        self._ui = Ui_ImportDialog()
        self._ui.setupUi(self)

        self._dialog = None
        #: DP-1182. The box of each chosen surface file, in file units, read
        #: once when the files are chosen and re-scaled on a unit change.
        self._measured = {}
        self._suggested = None
        self._sizeLabel = QLabel(self)
        self._sizeLabel.setObjectName('modelSize')
        self._sizeLabel.setWordWrap(True)
        self._sizeLabel.setVisible(False)
        layout = self._ui.verticalLayout
        layout.insertWidget(layout.indexOf(self._ui.unitRow) + 1,
                            self._sizeLabel)

        for label, value in UNIT_CHOICES:
            self._ui.unit.addItem(label, value)
        self._ui.unit.setCurrentIndex(
            self._ui.unit.findData(app.settings.getRecentImportUnit()))
        self._ui.buttonBox.button(QDialogButtonBox.StandardButton.Ok).setEnabled(False)
        # DP-6596 (dialog review 2026-12-04). Feature angle was a text box
        # with an integer validator and no unit; DP-637 had to refuse at OK
        # whatever a paste left in it. It is a whole-degree box from 1 to
        # 179 with `deg` in it, so nothing else can be typed. Same
        # objectName; `featureAngle()` hands the import the same text
        # ('60') the text box did.
        self._ui.featureAngle = self._angleBox(self._ui.featureAngle)
        self._angleNote = QLabel(self._ui.splitSurface)
        self._angleNote.setObjectName('featureAngleNote')
        self._angleNote.setProperty('foammeshTone', 'muted')
        self._angleNote.setWordWrap(True)
        self._angleNote.setVisible(False)
        self._ui.formLayout.addRow('', self._angleNote)
        # Plan 40 UXA2 (#31). The split angle starts from the project's
        # feature angle rather than from a number of its own.
        try:
            from foammesh.core.facade.feature_angle import import_split_angle
            self.setStartingAngle(import_split_angle(
                app.db.getValue('mesh/featureAngle')))
        except Exception:                                    # noqa: BLE001
            pass

        # DP-6596. The empty Files box said nothing about what goes in it.
        self._filesHint = QLabel(self.tr(
            'No files chosen. Press Select, or drop FoamCAD, STL, OBJ, STEP, '
            'IGES or BREP files here.'), self._ui.files.viewport())
        self._filesHint.setObjectName('filesHint')
        self._filesHint.setProperty('foammeshTone', 'muted')
        self._filesHint.setWordWrap(True)
        # DP-6660: a wrapping paragraph is ranged left (DP-220).
        self._filesHint.setAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self._filesHint.setAttribute(
            Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self._ui.files.viewport().installEventFilter(self)
        self.setAcceptDrops(True)
        self._refreshFilesHint()

        #: Plan 54 R1. The Target and Mesher rows, on a sheet whose import
        #: makes the case; None when the case already has geometry (its pair
        #: was chosen when it was made).
        self._routeRows = None
        self._routeWriting = False
        if routeProbe is not False and self._importMakesTheCase():
            self._addRouteRows(routeProbe)

        self._connectSignalsSlots()

    @staticmethod
    def _importMakesTheCase() -> bool:
        """Whether the open case is the untitled, empty one made for this
        import (File → Import with nothing open)."""
        try:
            from foammesh.view import foamcad_load
            return foamcad_load.open_case_is_empty()
        except Exception:                                    # noqa: BLE001
            return False

    def _addRouteRows(self, probe=None):
        from widgets.new_project_route import ProjectRouteRows
        from foammesh.core.case import route as case_route
        try:
            held = case_route.of_configuration(app.db)
        except Exception:                                    # noqa: BLE001
            held = None
        holder = QWidget(self)
        holder.setObjectName('importRoute')
        form = QFormLayout(holder)
        form.setContentsMargins(0, 0, 0, 0)
        self._routeRows = ProjectRouteRows(form, 0, held, probe=probe)
        layout = self._ui.verticalLayout
        layout.insertWidget(layout.indexOf(self._ui.splitSurface), holder)

    def routeRows(self):
        """Plan 54 R1. The Target and Mesher rows, or None."""
        return self._routeRows

    def route(self):
        """Plan 54 R1. The pair chosen on the sheet, or None when the
        sheet does not ask."""
        return None if self._routeRows is None else self._routeRows.route()

    def showEvent(self, event):
        super().showEvent(event)
        if self._routeRows is not None and not self._routeRows._probeStarted:
            self._routeRows.startProbes()

    def _angleBox(self, old):
        """The whole-degree Feature angle box, put where the text box was."""
        # DP-6660: the app's whole-number box, the unit beside it (DP-164).
        box = CompactSpinBox(old.parentWidget())
        box.setObjectName(old.objectName())
        box.setRange(*FEATURE_ANGLE_BOX)
        box.setValue(60)
        box.setKeyboardTracking(False)
        box.setCorrectionMode(QAbstractSpinBox.CorrectionMode.CorrectToNearestValue)
        box.setToolTip(self.tr(
            'Surfaces are split where neighbouring facets meet at more than '
            'this angle. Whole degrees from {0} to {1}.').format(
                *FEATURE_ANGLE_BOX))
        box.setAccessibleName(self.tr('Feature angle'))
        self._ui.formLayout.replaceWidget(
            old, unit_cell(box, 'deg', old.parentWidget()))
        self._ui.label_2.setBuddy(box)
        old.setObjectName('')
        old.setParent(None)
        old.deleteLater()
        return box

    def setStartingAngle(self, degrees) -> None:
        """Start the box at ``degrees``; say so when it is outside 1-179.

        The value comes from the project feature angle (twice it, capped at
        180). The box cannot hold 0 or 180, so such a value is moved to the
        nearest end and the note under the box says what the project gave,
        rather than changing it without a word.
        """
        # Dialog review API parity: the numbers and the note are
        # feature_angle.import_split_start's, which geometry.import's reply
        # and geometry.import.split_angle give a client.
        _degrees, shown, note = feature_angle.import_split_start(degrees)
        self._ui.featureAngle.setValue(shown)
        if note:
            self._angleNote.setText(note)
            self._angleNote.setVisible(True)
        else:
            self._angleNote.setVisible(False)

    def eventFilter(self, watched, event):
        if (watched is self._ui.files.viewport()
                and event.type() == QEvent.Type.Resize):
            self._filesHint.setGeometry(watched.rect().adjusted(8, 8, -8, -8))
        return super().eventFilter(watched, event)

    def _refreshFilesHint(self):
        self._filesHint.setGeometry(
            self._ui.files.viewport().rect().adjusted(8, 8, -8, -8))
        self._filesHint.setVisible(self._ui.files.count() == 0)

    @staticmethod
    def _droppedFiles(mime):
        if mime is None or not mime.hasUrls():
            return []
        return [url.toLocalFile() for url in mime.urls()
                if url.isLocalFile()
                and Path(url.toLocalFile()).suffix.lower() in GEOMETRY_SUFFIXES]

    def dragEnterEvent(self, event):
        if self._droppedFiles(event.mimeData()):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragMoveEvent(self, event):
        self.dragEnterEvent(event)

    def dropEvent(self, event):
        files = self._droppedFiles(event.mimeData())
        if files:
            event.acceptProposedAction()
            self._filesSelected(files)
        else:
            event.ignore()

    def files(self):
        return [Path(self._ui.files.item(i).text()) for i in range(self._ui.files.count())]

    def unit(self) -> str:
        """The declared unit, or ``'m'`` when the files declare their own.

        A STEP file states its unit and the importer honours it; returning the
        combo's value for one would scale it twice.
        """
        if all(path.suffix.lower() in SELF_DESCRIBING for path in self.files()):
            return 'm'
        return self._ui.unit.currentData() or 'm'

    def featureAngle(self):
        # DP-6596. The box holds a whole number of degrees; it reaches the
        # import as the same text the old text box gave ('60').
        return (str(self._ui.featureAngle.value())
                if self._ui.splitSurface.isChecked() else None)

    def _connectSignalsSlots(self):
        self._ui.select.clicked.connect(self._openFileDialog)
        self._ui.unit.currentIndexChanged.connect(self._showSize)
        self._ui.unit.currentIndexChanged.connect(self._refreshHint)

    def _openFileDialog(self):
        self._dialog = QFileDialog(self, self.tr('Select geometry file'), app.settings.getRecentImportDirectory(), ';;'.join(FILE_FILTERS))
        self._dialog.setFileMode(QFileDialog.FileMode.ExistingFiles)
        self._dialog.setAcceptMode(QFileDialog.AcceptMode.AcceptOpen)
        self._dialog.filesSelected.connect(self._filesSelected)
        self._dialog.open()

    def _filesSelected(self, files):
        model = foamcad_among(files)
        if model is not None:
            self._receiveFoamCad(model, len(files) - 1)
            return
        self._ui.files.clear()
        for f in files:
            self._ui.files.addItem(QListWidgetItem(f))

        self._ui.buttonBox.button(QDialogButtonBox.StandardButton.Ok).setEnabled(True)
        self._refreshFilesHint()

        app.settings.updateRecentImportDirectory(Path(files[0]).parent)
        self._measured = {path: _fileBounds(path) for path in self.files()
                          if path.suffix.lower() in MEASURABLE}
        self._suggestUnit()
        self._showSize()

    def _receiveFoamCad(self, path, leftOut=0):
        """A FoamCAD model was chosen or dropped: the window loads it.

        Loading the file is the apply, so there is no unit to ask for and
        nothing to press OK on. This dialog closes without importing, and
        the window loads the model on its own; any other file chosen with it
        is left out, and the window says so.
        """
        app.settings.updateRecentImportDirectory(path.parent)
        self.reject()
        app.window.receiveFoamCad(path, leftOut=leftOut)

    def sizeText(self) -> str:
        """The chosen files' size in the chosen unit, or why it is not known.

        DP-1182. The dialog said which unit a diagonal suggested and nothing
        else, so a user could not check the one number that settles the
        unit -- how big the part is -- before committing to it. Every
        surface file chosen is measured (their combined box), scaled by the
        unit they are declared in and written the way the rest of the
        window writes a length. A CAD file is measured by the import itself,
        and the line says that rather than leaving it out silently.
        """
        paths = self.files()
        if not paths:
            return ''
        cad = [path for path in paths if path.suffix.lower() not in MEASURABLE]
        bounds = union_bounds(box for box in self._measured.values()
                              if box is not None)
        size = ''
        if bounds is not None:
            unit = self._ui.unit.currentData() or 'm'
            size = format_size(bounds, UNIT_TO_M.get(unit, 1.0))
        if size:
            text = self.tr('Size: {0}').format(size)
            if len(paths) > 1:
                text = self.tr('Size of the surface files together: {0}'
                               ).format(size)
            if cad:
                text += self.tr('. CAD files are measured on import.')
            return text
        if cad:
            return self.tr('The size of a CAD file is shown on the Geometry '
                           'page once it is imported.')
        return self.tr('The size could not be read from the chosen files.')

    def _showSize(self, *_args):
        text = self.sizeText()
        self._sizeLabel.setText(text)
        self._sizeLabel.setVisible(bool(text))

    def refusal(self):
        """Why OK cannot import this selection, or ``None``."""
        model = foamcad_among(self.files())
        if model is not None:
            # Choosing or dropping one never fills the list (it is handed to
            # the window at once); this answers any other caller.
            return self.tr(
                '{0} is a FoamCAD model. It is loaded on its own, with its '
                'names, regions and pairs, not imported as a geometry file.'
            ).format(model.name)
        if self._ui.splitSurface.isChecked():
            try:
                parseFeatureAngle(self.featureAngle())
            except ValueError as error:
                return str(error)
        # SG22 (Q1 C): the mix of CAD and surfaces is not judged here. The
        # import is the same for both engines; a mesher that cannot take the
        # mix refuses it on its own first page (choosing the engine), and the
        # Convert CAD to surface button on Geometry is the way through.
        return None

    def accept(self):
        refusal = self.refusal()
        if refusal:
            messages.warning(self, self.tr('Import geometry'), refusal)
            return
        # Remembered so the next import opens on what this one used; the
        # measured suggestion still overrides it once files are chosen.
        app.settings.updateRecentImportUnit(self._ui.unit.currentData() or 'mm')
        if self._routeRows is None:
            super().accept()
            return
        self._writeRouteThenAccept()

    def _writeRouteThenAccept(self):
        """Plan 54 R1. Write the target and the mesher chosen, in one
        transaction, and only then let the import start. A refusal is shown
        and the sheet stays open."""
        from foammesh.core.case import route as case_route
        from foammesh.view.facade_client import submit
        if self._routeWriting:
            return
        route = self._routeRows.route()
        try:
            held = case_route.of_configuration(app.db)
        except Exception:                                    # noqa: BLE001
            held = None
        if held == route.to_dict():
            self._routeAccepted(route)
            return
        self._routeWriting = True

        def done(_result):
            self._routeWriting = False
            self._routeAccepted(route)

        def failed(error):
            self._routeWriting = False
            messages.warning(self, self.tr('Import geometry'),
                             str(getattr(error, 'message', '') or error))

        submit(app.facadeClient, 'mesh.target_solver.set',
               {'target_solver': route.target_solver,
                'engine_id': route.engine_id}, then=done, on_error=failed)

    def _routeAccepted(self, route):
        try:
            app.settings.updateLastRoute(route.engine_id, route.target_solver)
        except Exception:                                    # noqa: BLE001
            pass
        QDialog.accept(self)

    def _suggestUnit(self):
        """Read the model's size and propose the unit that makes it plausible.

        A guess, offered rather than applied silently: the combo is preselected
        and the reasoning is shown beside it, so a user who disagrees changes
        one control instead of discovering the mistake three steps later in a
        refinement level that makes no sense.
        """
        self._suggested = None
        paths = self.files()
        selfDescribing = all(
            path.suffix.lower() in SELF_DESCRIBING for path in paths)
        self._ui.unitRow.setVisible(not selfDescribing)
        if selfDescribing:
            self._ui.unitHint.setText('')
            return

        diagonal = None
        for path in paths:
            # The boxes read when the files were chosen (DP-1182), so the
            # file is not read a second time for the hint.
            box = (self._measured[path] if path in self._measured
                   else _fileBounds(path))
            diagonal = _diagonalOf(box)
            if diagonal is not None:
                break
        if diagonal is None:
            self._ui.unitHint.setText('')
            return
        suggestion = suggest_unit(diagonal)
        self._suggested = (suggestion, diagonal)
        if suggestion.unit in UNIT_TO_M:
            index = self._ui.unit.findData(suggestion.unit)
            if index >= 0:
                self._ui.unit.setCurrentIndex(index)
        self._ui.unitHint.setText(
            suggestion.message if suggestion.confident
            else self.tr('{0} Please check.').format(suggestion.message))

    def _refreshHint(self, *_args):
        """DP-6125. The hint follows the unit now chosen, not the guess.

        It went on saying "read as millimetres" after the user picked metres,
        which made the line beside the control contradict the control.
        """
        held = getattr(self, '_suggested', None)
        if held is None:
            return
        suggestion, diagonal = held
        chosen = self._ui.unit.currentData()
        if chosen == suggestion.unit or chosen not in UNIT_TO_M:
            return
        self._ui.unitHint.setText(self.tr(
            'Diagonal {0} read as {1}. FoamMesh guessed {2}; check which '
            'is right.').format(
                format_length_in(diagonal, chosen), chosen, suggestion.unit))


def format_length_in(raw_diagonal, unit) -> str:
    """*raw_diagonal* (file units) written in metres for the unit *unit*."""
    from foammesh.core.geometry.units import _length_text
    return _length_text(raw_diagonal * UNIT_TO_M.get(unit, 1.0))


def _fileBounds(path):
    """The box of one STL/OBJ file in file units, or ``None``."""
    from vtkmodules.vtkIOGeometry import vtkOBJReader, vtkSTLReader

    suffix = Path(path).suffix.lower()
    if suffix == '.stl':
        reader = vtkSTLReader()
    elif suffix == '.obj':
        reader = vtkOBJReader()
    else:
        return None
    try:
        reader.SetFileName(str(path))
        reader.Update()
        data = reader.GetOutput()
        if data is None or data.GetNumberOfPoints() == 0:
            return None
        return tuple(float(value) for value in data.GetBounds())
    except Exception:                                          # noqa: BLE001
        # A file the reader cannot open is the import's problem to report,
        # not the unit hint's. Fall through and leave the combo alone.
        return None


def _diagonalOf(bounds):
    import math

    if bounds is None:
        return None
    x0, x1, y0, y1, z0, z1 = bounds
    return math.dist((x0, y0, z0), (x1, y1, z1))


def _diagonal(paths):
    """Bounding-box diagonal of the first readable surface, in file units."""
    for path in paths:
        diagonal = _diagonalOf(_fileBounds(path))
        if diagonal is not None:
            return diagonal
    return None
